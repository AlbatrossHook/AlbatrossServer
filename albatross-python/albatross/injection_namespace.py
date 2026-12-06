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
"""按次注入命名空间（B 档）：主机侧改写框架 app agent dex + 插件 dex。

构建期命名空间（`script/apply_namespace.py` + `update_resource.py --namespace`）
把整棵 Java 树改名后重新编译，命名空间从此固定在载荷里。这里不走重编译：
用 `dex_namespace` 这个真 dex 重建器在**推送前**把类名重写一遍，同一份已编译
产物因此可以每次注入换一个命名空间（`albatross inject --random-namespace`）。

边界：

  * 只覆盖 **app agent (app_agent.dex) + 插件 dex**；`system_server.dex` 是常驻
    单例，换名必须重启 system_server（小米/红米是整机重启），不在按次范围。
  * 同一个进程只能有一个框架命名空间：agent 一旦加载，改名要重启进程
    （`--restart` / 冷启动）。插件必须与"当前 agent 内容"的命名空间一致。
  * 带 `.so` 的插件默认保留**插件自己**的类名（`Java_<pkg>_<cls>_...` 静态导出
    不会失配），只把对框架类的引用改到新命名空间。
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os

from . import class_map
from . import dex_namespace
from .common import Configuration
from .exceptions import PluginInjectionError

# 相对 resource 命名空间（如 "core/Albatross"）的框架类集合；插件重写时用来
# 判断某个 qing.albatross.* 引用到底是不是框架类。按 (路径, mtime, size) 缓存。
_FRAMEWORK_RELATIVE_CACHE = {}


def resource_namespace() -> str:
  """当前载荷（resource）自带的命名空间。"""
  return Configuration.namespace


_RESOURCE_MANIFEST_CACHE = {}


def resource_manifest() -> dict:
  """resource/namespace.json（发布载荷自带的命名空间/映射版本）。"""
  try:
    path = os.path.join(Configuration.resource_dir, 'namespace.json')
  except Exception:
    return {}
  signature = _file_signature(path)
  cached = _RESOURCE_MANIFEST_CACHE.get(path)
  if cached is not None and cached[0] == signature:
    return cached[1]
  try:
    with open(path, encoding='utf-8') as fp:
      value = json.load(fp)
    if not isinstance(value, dict):
      value = {}
  except (OSError, ValueError):
    value = {}
  _RESOURCE_MANIFEST_CACHE[path] = (signature, value)
  return value


def manifest_system_namespace() -> str | None:
  """核心包 `namespace.json` 声明的 system_server 目标命名空间。

  `manager_namespace` 优先：canonical 载荷 + 改名注入时，核心包里的 agent /
  system_server dex 仍是 canonical，由根服务 `prepare_core` 在设备上改写到这个
  命名空间；没有该字段的旧 manifest 用 `namespace`（整树改名载荷本身就是它）。

  文件缺失/损坏/值非法返回 None —— 调用方必须显式告警再按 canonical 处理，
  不能把"读不到"当成"设备上就是 canonical"（设备核心包可能来自别的客户端，
）。
  """
  manifest = resource_manifest()
  if not manifest:
    return None
  value = manifest.get('manager_namespace') or manifest.get('namespace')
  if not isinstance(value, str) or not value.strip():
    return None
  try:
    return dex_namespace.validate_namespace(value)
  except dex_namespace.DexNamespaceError:
    return None


def payload_class_map_error() -> str | None:
  """载荷的类/包映射版本与当前 class_map 不一致时的错误说明。"""
  manifest = resource_manifest()
  namespace = manifest.get('namespace')
  if not namespace or class_map.is_canonical(namespace):
    return None
  version = manifest.get('class_map_version')
  if version == class_map.CLASS_MAP_VERSION:
    return None
  return (
    f'payload class_map_version={version!r} (namespace {namespace!r}), expected '
    f'{class_map.CLASS_MAP_VERSION}; the payload predates the current class/package '
    f'mapping — rebuild it (script/build_namespaced_release.sh / update_resource.py)')


def _file_signature(path):
  try:
    stat = os.stat(path)
  except OSError:
    return None
  return (stat.st_mtime_ns, stat.st_size)


def framework_relative_types() -> frozenset:
  """框架 dex 里定义的类（相对包路径），插件重写时用于识别框架引用。"""
  paths = [Configuration.app_agent_file, Configuration.system_server_agent_file]
  signature = tuple((path, _file_signature(path)) for path in paths)
  cached = _FRAMEWORK_RELATIVE_CACHE.get(signature)
  if cached is not None:
    return cached
  datas = []
  for path in paths:
    try:
      with open(path, 'rb') as fp:
        datas.append(fp.read())
    except OSError:
      datas.append(b'')
  from .common import logger
  try:
    value = dex_namespace.framework_relative_types(datas)
  except dex_namespace.DexNamespaceError as exc:
    logger.warning(f'framework namespace probe failed ({exc}); plugin rewrite falls back '
                   'to the FRAMEWORK_SUBPACKAGES rule')
    value = frozenset()
  _FRAMEWORK_RELATIVE_CACHE.clear()
  _FRAMEWORK_RELATIVE_CACHE[signature] = value
  return value


_SOURCE_SHA_CACHE = {}


def app_agent_source_sha256() -> str:
  """resource 里 app_agent.dex 的内容指纹；用于判断设备上那份内容属于哪次载荷。"""
  path = Configuration.app_agent_file
  signature = (path, _file_signature(path))
  cached = _SOURCE_SHA_CACHE.get(signature)
  if cached is not None:
    return cached
  try:
    with open(path, 'rb') as fp:
      value = hashlib.sha256(fp.read()).hexdigest()
  except OSError:
    value = ''
  _SOURCE_SHA_CACHE.clear()
  _SOURCE_SHA_CACHE[signature] = value
  return value


def namespace_from_core_class(descriptor) -> str | None:
  """`<ns>/<mapped core 包>/<Mapped>`（或点号形式）-> `<ns>`。

  类名和子包段都可能被命名空间映射；core 的 canonical 相对路径是
  `core/Albatross`（1 段包 + 类名），包深度保持不变 ⇒ namespace = 去掉最后两段。
  再用 `map_relative(candidate, 'core/Albatross')` 校验一遍，避免把别的类误判成
  core。
  """
  value = (descriptor or '').strip()
  if value.startswith('L') and value.endswith(';'):
    value = value[1:-1]
  value = value.replace('.', '/')
  parts = [part for part in value.split('/') if part]
  if len(parts) < 3:
    return None
  candidate = '.'.join(parts[:-2])
  try:
    candidate = dex_namespace.validate_namespace(candidate)
  except dex_namespace.DexNamespaceError:
    return None
  expected = (candidate.replace('.', '/') + '/'
              + class_map.map_relative(candidate, 'core/Albatross'))
  if value == expected or value.endswith('/core/Albatross'):
    return candidate
  return None


_DETECT_CACHE = {}


def resource_agent_namespace():
  """payload 的 app_agent.dex 实际构建时的命名空间（探测失败返回 None）。"""
  path = Configuration.app_agent_file
  signature = (path, _file_signature(path))
  if ('detect',) + signature in _DETECT_CACHE:
    return _DETECT_CACHE[('detect',) + signature]
  value = None
  try:
    with open(path, 'rb') as fp:
      data = fp.read()
    value = dex_namespace.detect_namespace(data, 'framework')
  except (OSError, dex_namespace.DexNamespaceError):
    value = None
  _DETECT_CACHE[('detect',) + signature] = value
  return value


_PINNED_CACHE = {}


def _scan_device_namespace_records():
  """扫 device_config 里的命名空间记录 -> `(pins, by_target)`。

  pins = {(target, input_sha256)}（缓存修剪的保护集）；by_target = {target: [serial...]}
  （给人看）。只看 `data.agent_namespace` 记录；坏文件跳过。目录 mtime 变了才重扫。
  """
  device_dir = os.path.join(Configuration.config_dir, 'device')
  try:
    names = sorted(name for name in os.listdir(device_dir) if name.endswith('.json'))
    signature = (device_dir, tuple(
      (name, os.path.getmtime(os.path.join(device_dir, name))) for name in names))
  except OSError:
    return frozenset(), {}
  cached = _PINNED_CACHE.get(signature)
  if cached is not None:
    return cached
  pins = set()
  by_target = {}
  for name in names:
    try:
      with open(os.path.join(device_dir, name), encoding='utf-8') as fp:
        payload = json.load(fp)
    except (OSError, ValueError):
      continue
    record = (payload.get('data') or {}).get('agent_namespace') or {}
    target = record.get('namespace')
    source_sha = record.get('source_sha256')
    if not target:
      continue
    serial = name[len('device_'):-len('_config.json')] if name.startswith('device_') \
      and name.endswith('_config.json') else name
    by_target.setdefault(target, []).append(serial)
    if source_sha:
      pins.add((target, source_sha))
  value = (frozenset(pins), {key: sorted(set(value)) for key, value in by_target.items()})
  _PINNED_CACHE.clear()
  _PINNED_CACHE[signature] = value
  return value


def pinned_namespaces() -> frozenset:
  """device_config 里记录的 `(target, input_sha256)`：缓存修剪时**永不淘汰**。

  这些条目是某台设备的"默认命名空间"（下次 set 要命中）；否则活动命名空间数超过 KEEP
  时会退化成"每次 set 都 miss、淘汰别人的条目"的抖动。只看记录里带 source_sha256 的。
  """
  return _scan_device_namespace_records()[0]


def pinned_device_map() -> dict:
  """`{命名空间: [设备 serial...]}`（给人看/给 cache list 标注用）。"""
  return _scan_device_namespace_records()[1]


def payload_namespace() -> str:
  """payload 的 app_agent.dex **实际**构建时的命名空间（探测不出时回退配置值）。

    注入改写必须从它出发：配置值（`namespace=`/`ALBATROSS_NAMESPACE`）可能与载荷不一致，
    拿配置值当源会误判"目标 == 源，不需要重写"（见 `namespace_status()` 的告警）。
  """
  return resource_agent_namespace() or resource_namespace()


def namespace_status() -> dict:
  """配置值 vs payload 实际值；`mismatch` 非空表示插件编译会走错 classpath。"""
  configured = Configuration.namespace
  detected = resource_agent_namespace()
  mismatch = None
  version_error = payload_class_map_error()
  if version_error:
    mismatch = version_error
  elif detected and detected != configured:
    mismatch = (
      f'namespace mismatch: configuration says {configured!r} but '
      f'{Configuration.app_agent_file} is built for {detected!r}; per-injection rewrites '
      f'still start from the payload ({detected!r}), but plugin source compilation uses the '
      f'configured value and will fail — fix namespace= / ALBATROSS_NAMESPACE, or point '
      f'resource_dir at the matching payload')
  elif not detected and not class_map.is_canonical(configured):
    mismatch = (
      f'cannot detect the framework namespace of {Configuration.app_agent_file} '
      f'(configuration says {configured!r}); the payload may be stale/corrupt — '
      f'rebuild it for class_map v{class_map.CLASS_MAP_VERSION}')
  return {
    'configured': configured,
    'payload': detected,
    'ok': mismatch is None,
    'mismatch': mismatch,
  }


def namespace_mismatch():
  return namespace_status()['mismatch']


def resolve_namespace(explicit=None, *, random=False, seed=None, current=None) -> str:
  """当前注入要用的命名空间。

  优先级：--random-namespace > --namespace > 设备上记录的当前内容 > resource。
  """
  if random:
    return dex_namespace.random_namespace(seed)
  if explicit:
    try:
      return dex_namespace.validate_namespace(explicit)
    except dex_namespace.DexNamespaceError as exc:
      raise PluginInjectionError(str(exc)) from exc
  if current:
    return current
  return resource_namespace()


def mapped_class_name(namespace, relative) -> str:
  """`(ns, core/Albatross)` -> `<ns slash>/core/<Mapped>`（类简单名也映射）。"""
  slash = namespace.replace('.', '/')
  rel = relative if class_map.is_canonical(namespace) else class_map.map_relative(
    namespace, relative)
  return f'{slash}/{rel}'


def _plugin_own_packages(plugin_class):
  """插件入口类所在包（含子包）——插件自身类名映射的范围。"""
  if not plugin_class:
    return None
  package = str(plugin_class).rpartition('.')[0]
  return (package,) if package else None


@dataclasses.dataclass(frozen=True)
class InjectionNamespace:
  """一次注入用的命名空间计划（命名空间 + 类名 + 重建后的 host dex 路径）。"""

  namespace: str
  albatross_class_name: str
  agent_class: str
  app_agent_dex: str
  resource_namespace: str
  framework_relative: frozenset
  native_plan: dex_namespace.NativeMethodPlan | None = None

  @property
  def renamed(self) -> bool:
    return self.namespace != self.resource_namespace

  @property
  def p4(self) -> bool:
    return bool(self.native_plan)

  def map_plugin_class(self, plugin_class, *, rename_own_classes: bool = True):
    if not plugin_class or not self.renamed:
      return plugin_class
    return dex_namespace.rewrite_class_name(
      plugin_class, self.resource_namespace, self.namespace,
      framework_relative=self.framework_relative,
      rename_own_classes=rename_own_classes,
      own_packages=_plugin_own_packages(plugin_class))

  def rewrite_plugin(self, plugin_dex, plugin_class=None, *, rename_own_classes: bool = True,
      source_namespace=None):
    """把插件 dex 改写到本命名空间；返回 (host dex 路径, 映射后的插件类名)。

    两种情况：
      * source != target：整份 dex 重写（框架引用 + 入口包内 own 类的包段/类名）；
      * source == target：插件已按目标命名空间构建（源码构建产物在
        `plugin_builder` 阶段已完成包段/类名映射）→ 原样返回；有 P4 计划时
        仍必须走 `prepare_artifact` 的 foreign-seed 一致性断言，不能把
        “没有 canonical 残留”误判成“与本 seed 一致”；
      * 探测不到源命名空间（纯 native / 独立类）：原样返回。
    """
    if not plugin_dex:
      return plugin_dex, plugin_class
    try:
      source = source_namespace or dex_namespace.detect_artifact_namespace(plugin_dex, 'plugin')
    except (dex_namespace.DexNamespaceError, OSError) as exc:
      raise PluginInjectionError(f'cannot inspect plugin {plugin_dex}: {exc}') from exc
    if not source:
      return plugin_dex, plugin_class
    if source == self.namespace and not self.native_plan:
      return plugin_dex, plugin_class
    own_packages = _plugin_own_packages(plugin_class)
    try:
      rewritten = dex_namespace.prepare_artifact(
        plugin_dex, self.namespace, kind='plugin',
        framework_relative=self.framework_relative,
        rename_own_classes=rename_own_classes,
        own_packages=own_packages,
        protected=pinned_namespaces(),
        native_plan=self.native_plan)
      mapped_class = plugin_class
      if plugin_class and source != self.namespace:
        mapped_class = dex_namespace.rewrite_class_name(
          plugin_class, source, self.namespace,
          framework_relative=self.framework_relative,
          rename_own_classes=rename_own_classes,
          own_packages=own_packages)
    except dex_namespace.DexNamespaceError as exc:
      raise PluginInjectionError(f'failed to rewrite plugin {plugin_dex}: {exc}') from exc
    return rewritten, mapped_class

  def rewrite_framework_dex(self, path):
    """system_server agent 等 framework dex：按本计划命名空间 + P4 重写。"""
    try:
      return dex_namespace.prepare_artifact(
        path, self.namespace, kind='framework',
        framework_relative=self.framework_relative,
        protected=pinned_namespaces(),
        native_plan=self.native_plan)
    except dex_namespace.DexNamespaceError as exc:
      raise PluginInjectionError(f'failed to rewrite framework dex {path}: {exc}') from exc


def framework_dex_for(path, namespace=None):
  """只做 framework dex 重写（不构建 app_agent plan；system_server 推送用）。

  P4 元数据存在时，canonical 的 system_server.dex 也会在 host 侧改成 mapped
  方法名；源命名空间 == 目标命名空间时由 `prepare_artifact` 的 P4 分支负责。
  """
  target = dex_namespace.validate_namespace(namespace or Configuration.namespace)
  try:
    return dex_namespace.prepare_artifact(
      path, target, kind='framework',
      native_plan=Configuration.native_methods,
      protected=pinned_namespaces())
  except dex_namespace.DexNamespaceError as exc:
    raise PluginInjectionError(f'failed to rewrite framework dex {path}: {exc}') from exc


def plugin_plan(namespace) -> InjectionNamespace:
  """只给**插件**改写用的计划：不构建 app_agent.dex。

  system_server 插件与 app 插件共用同一个改写器，但不需要 app agent：`plan()`
  会顺带把 2.7MB 的 app_agent.dex 重写到目标命名空间，载荷缺失/探测失败时还会
  直接抛错，把"只要加载一个系统插件"的链路一起带死。真正的 dex 改写仍然走
  `dex_namespace.prepare_artifact` 的内容寻址缓存（同一份插件反复加载直接命中）。
  """
  target = dex_namespace.validate_namespace(namespace)
  version_error = payload_class_map_error()
  if version_error:
    raise PluginInjectionError(version_error)
  return InjectionNamespace(
    namespace=target,
    albatross_class_name=mapped_class_name(target, 'core/Albatross'),
    agent_class=mapped_class_name(target, 'app/agent/AppInjectAgent'),
    app_agent_dex='',
    resource_namespace=payload_namespace(),
    framework_relative=framework_relative_types(),
    native_plan=Configuration.native_methods)


INJECTION_NAMESPACE_CACHE = {}


_PLAN_CACHE_LIMIT = 16


def _plan_cache_key(target: str) -> tuple:
  """plan 缓存的 key：命名空间 + 载荷内容 + 映射算法版本。

  只按 namespace 做 key 时，换 resource（载荷/agent dex 变了）或 class_map 升级后
  旧 plan 会继续被复用：app_agent_dex 指向旧产物、framework_relative 是旧集合，
  而 prepare_artifact 的命中校验只比"缓存文件自身 vs 它自己的 meta"，查不出这种
  语义陈旧（2026-11-14 审核 F6）。
  """
  return (
    target,
    app_agent_source_sha256(),
    _file_signature(Configuration.app_agent_file),
    _file_signature(Configuration.system_server_agent_file),
    class_map.CLASS_MAP_VERSION,
    getattr(class_map, '_CLASS_NAME_MAP_VERSION', 0),
    getattr(class_map, '_PACKAGE_MAP_VERSION', 0),
    dex_namespace.rebuilder_fingerprint(),
    Configuration.native_methods.fingerprint(),
  )


def _plan_cache_get(key):
  value = INJECTION_NAMESPACE_CACHE.get(key)
  if value is None:
    return None
  # 缓存修剪（KEEP/MIN_AGE）可能已把产物删掉：路径没了就当 miss 重建，
  # 不要把不存在的文件推给设备。
  if not os.path.exists(value.app_agent_dex):
    INJECTION_NAMESPACE_CACHE.pop(key, None)
    return None
  return value


def _plan_cache_put(key, value):
  INJECTION_NAMESPACE_CACHE[key] = value
  while len(INJECTION_NAMESPACE_CACHE) > _PLAN_CACHE_LIMIT:
    INJECTION_NAMESPACE_CACHE.pop(next(iter(INJECTION_NAMESPACE_CACHE)))


def plan(namespace) -> InjectionNamespace:
  """构造注入计划：必要时把 resource 的 app_agent.dex 重写到 namespace。"""
  target = dex_namespace.validate_namespace(namespace)
  # fail-closed 的版本门控必须在缓存命中**之前**：载荷与 class_map 版本不符时，
  # 缓存里的 plan 同样不可信（旧代码先查缓存再校验，等于把门控绕过去了）。
  version_error = payload_class_map_error()
  if version_error:
    raise PluginInjectionError(version_error)
  key = _plan_cache_key(target)
  cached = _plan_cache_get(key)
  if cached is not None:
    return cached
  source = payload_namespace()
  detected = resource_agent_namespace()
  native_plan = Configuration.native_methods
  if target == source:
    # v1 载荷（只换包前缀、类名还是 canonical）detect 不出来；target == source
    # 会直接复用 raw dex，而 native/Java 侧按 v2 的映射类名去找，必然
    # DEX_CLASS_NO_FIND。宁可在这里 fail-closed，也不要静默注入坏载荷。
    if not class_map.is_canonical(target) and not detected:
      raise PluginInjectionError(
        f'cannot detect the framework namespace of {Configuration.app_agent_file} '
        f'for {target!r}; rebuild the payload (class_map v{class_map.CLASS_MAP_VERSION})')
    # P4：即使命名空间不变，resource 里的 canonical agent dex 也要先改成 mapped
    # 方法名；已按本 seed 改写过的（发布流程重写过）由 prepare_artifact 内部的
    # needs_p4 短路原样复用。**不能只按 artifact_needs_native_method_rewrite
    # 预判再直通 raw 文件**：被别的 seed/mapping 改写过的 dex 已没有 canonical
    # 形态的声明、预判返回 False，直通会把 foreign mapping 推上设备（运行期
    # NoSuchMethodError）；prepare_artifact 本体先做 foreign-seed 一致性断言
    # （2026-11-25 审核 P1）。
    try:
      app_agent_dex = dex_namespace.prepare_artifact(
        Configuration.app_agent_file, target, kind='framework',
        source_namespace=source, protected=pinned_namespaces(),
        native_plan=native_plan)
    except dex_namespace.DexNamespaceError as exc:
      raise PluginInjectionError(
        f'failed to validate/rewrite app_agent.dex for {target!r}: {exc}') from exc
  else:
    try:
      # source_namespace 只传**实测**值：payload_namespace() 的回退值是配置值，
      # 拿它当源会让"探测失败"变成"按配置值静默改写"（产物近乎 no-op 还被当成
      # 目标命名空间推上设备）。探测失败就让 prepare_artifact 自己 fail-closed。
      app_agent_dex = dex_namespace.prepare_artifact(
        Configuration.app_agent_file, target, kind='framework', source_namespace=detected,
        protected=pinned_namespaces(), native_plan=native_plan)
    except dex_namespace.DexNamespaceError as exc:
      raise PluginInjectionError(
        f'failed to rebuild app_agent.dex for namespace {target}: {exc}') from exc
  # framework_relative 只在真正改写时用得上；默认路径（不换名）不读 dex，保持
  # 现有注入的开销不变。
  relative = framework_relative_types() if target != source else frozenset()
  injection = InjectionNamespace(
    namespace=target, albatross_class_name=mapped_class_name(target, 'core/Albatross'),
    agent_class=mapped_class_name(target, 'app/agent/AppInjectAgent'),
    app_agent_dex=app_agent_dex, resource_namespace=source, framework_relative=relative,
    native_plan=native_plan)
  _plan_cache_put(key, injection)
  return injection


def describe(namespace) -> str:
  """CLI/dry-run 输出用的一行说明。"""
  source = payload_namespace()
  target = dex_namespace.validate_namespace(namespace)
  if target == source:
    return f'{target} (resource 自带，未改写)'
  return f'{source} -> {target} (framework app_agent.dex + 插件 dex 主机侧重写)'
