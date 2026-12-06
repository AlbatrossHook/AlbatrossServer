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
"""主机侧 dex 命名空间重建器（按次注入改名）。

背景：`script/apply_namespace.py` 只能在**构建期**给整棵 Java 树换包前缀；
dex 里的类名是字符串表里的普通字符串，但每个引用都是**索引**，而索引表必须
有序 —— 所以"加载时改字符串"不成立（
apply_namespace.py 顶部注释）。这里做的是真重写：

  解析 → 改字符串 → 重排 string/type/proto/field/method/class_def 表 →
  重映射所有索引引用（指令/类数据/调试信息/注解/静态值/call site）→
  重算 signature/checksum。

排序与校验判据按 AOSP 源码（android-14/10）定，不凭记忆：

  * 字符串序：art/libdexfile/dex/dex_file_verifier.cc:2483
    CompareModifiedUtf8ToModifiedUtf8AsUtf16CodePointValues（utf-inl.h:72-97，
    按 **UTF-16 code unit** 比较，不是裸字节 memcmp）。
  * type_ids 按 descriptor_idx 严格递增（同文件 :2513）；
    proto_ids 先 return type 再参数表（:2570-2595）；
    field_ids (class,name,type)（:2633-2641）；
    method_ids (class,name,proto)（:2679-2687）。
  * class_data 的 field/method idx 严格递增（CheckOrder）；
    annotation_item 的 element name_idx 严格递增（:1111）；
    annotation_set_item 按 annotation 的 **type_idx** 递增（:2953）；
    type_list 只查索引合法性（:1365-1380）⇒ 参数顺序必须原样保留。
  * FindTypeId(const char*) 对 type_ids 二分（dex_file.cc:377-395）⇒ 必须真排序。
  * map_list 条目按 offset 严格递增、类型不重复、data 段计数自洽（:653-720）。

工程约束：

  * 指令**只就地改索引字段、不改长度**（21c/22c/31c/35c/3rc/45cc/4rcc），
    code_item 大小不变 ⇒ 分支偏移/try 表/switch payload 偏移全部不受影响。
  * 16 位索引装不下（只可能是字符串/方法数 ≥64K）时 fail-closed 报错，不做
    jumbo 升级（那会改指令长度，进而要重算所有偏移，收益不抵风险）。
  * 数据段按类型分段重发（每类连续，符合 verifier 的段内遍历），段序保证依赖
    先行；共享项按旧 offset 记忆化，保留去重。
  * 源命名空间自动探测；目标 == 源时直接返回原字节（默认路径零改动）。
"""
from __future__ import annotations

import hashlib
import os
import random
import re
import secrets
import struct
import sys
import zlib
from dataclasses import dataclass

from . import class_map


# ---------------------------------------------------------------------------
# 命名空间词法：与 script/apply_namespace.py 保持同一套规则（两仓各自实现，
# 由 test/dex_namespace_rebuild_test.sh 交叉断言，防漂移）。
# ---------------------------------------------------------------------------
DEFAULT_NAMESPACE = 'qing.albatross'
CANONICAL = DEFAULT_NAMESPACE
MAX_NAMESPACE_LEN = 32
NAMESPACE_RE = re.compile(r'^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)?$')
RESERVED_ROOTS = frozenset({'java', 'javax', 'android', 'dalvik', 'kotlin', 'kotlinx', 'com', 'org', 'net'})

# 插件源码里真正属于"框架 API"的子包（与 plugin_builder 共用同一份，避免两处
# 判定漂移）。插件常把目标 app 的类名写成字符串（@TargetClass(className=
# "qing.albatross.demo.X")、广播 action、进程名 qing.albatross.inject_demo 等），
# 那些是 **目标 app 的身份**，不能跟着框架命名空间走。
FRAMEWORK_SUBPACKAGES = (
  'annotation', 'agent', 'app', 'binder', 'classloader', 'common', 'core',
  'exception', 'nativehook', 'plugin', 'reflection', 'search', 'server', 'tracker',
)
FRAMEWORK_SUBPACKAGE_SET = frozenset(FRAMEWORK_SUBPACKAGES)


class DexNamespaceError(Exception):
  """dex 重建/校验失败（fail-closed，绝不产出半成品）。"""


# --- P4（native 方法名）支持 ------------------------------------------------
#
# 源码层的 P4（script/obfuscate_native_method_names.py）要求先改 Java `native`
# 声明再重编 dex。这里提供**另一条路**：对已经编好的 dex 按 method_id 定向改名，
# 让 canonical 构建的 Java 产物也能配 P4 混淆过的 native lib（同 seed 同一份映射）。
#
# 映射是 name-only 的（script/lib/native_methods.py::method_map：sha256(seed+名字)），
# 但**不能按名字全局替换**：同一个名字可能是别的类里的普通方法/反射字符串。所以
# 还需要一份 canonical 形态的声明集合 `(class_descriptor, name, proto_descriptor)`，
# 由 framework dex 的 ACC_NATIVE class_data 派生；consumer dex 用同一集合匹配引用。
#
# `KEEP_CANONICAL_NATIVE_METHODS` 不能改：`initMethodNative` 用
# `initFieldOffsetNative` 的 ArtMethod 地址差标定 method_size，两者必须在
# method_ids 里相邻（与 dex 载荷混淆的打包约定一致）。
KEEP_CANONICAL_NATIVE_METHODS = frozenset((
  'initMethodNative',
  'initFieldOffsetNative',
))
ACC_NATIVE = 0x0100


def _descriptor_bytes(value) -> bytes:
  if isinstance(value, bytes):
    return value
  return str(value).encode('utf-8')


class NativeMethodPlan:
  """P4 方法名计划：name-only 映射 + canonical 声明集合。"""

  def __init__(self, methods=None, declarations=None, seed=''):
    self.methods = dict(methods or {})
    self.seed = str(seed or '')
    decls = set()
    for item in declarations or ():
      if not item or len(item) != 3:
        raise DexNamespaceError(
          'native_declarations entries must be (class_descriptor, name, proto)')
      cls, name, proto = item
      cls = _descriptor_bytes(cls)
      if not (cls.startswith(b'L') and cls.endswith(b';')):
        raise DexNamespaceError(
          f'native declaration class must be a descriptor like Lpkg/Cls;: {cls!r}')
      if not name or not proto:
        raise DexNamespaceError('native declaration name/proto must be non-empty')
      decls.add((cls, str(name), str(proto)))
    self.declarations = frozenset(decls)
    reverse = {}
    for canonical, mapped in self.methods.items():
      if not canonical or not mapped:
        raise DexNamespaceError('native_methods entries must be non-empty')
      if mapped in reverse and reverse[mapped] != canonical:
        raise DexNamespaceError(
          f'native method map is not injective: {canonical!r} and '
          f'{reverse[mapped]!r} both map to {mapped!r}')
      reverse[mapped] = canonical
    self.reverse = reverse

  def __bool__(self):
    return bool(self.methods)

  @classmethod
  def empty(cls):
    return cls()

  def mapped(self, canonical_name):
    return self.methods.get(canonical_name)

  def fingerprint(self) -> str:
    """缓存/计划身份：映射或声明集合变了就必须重建。"""
    digest = hashlib.sha256()
    digest.update(b'albatross-p4-native-methods-v1\0')
    digest.update(self.seed.encode('utf-8') + b'\0')
    for name in sorted(self.methods):
      digest.update(name.encode('utf-8') + b'\0')
      digest.update(self.methods[name].encode('utf-8') + b'\0')
    for cls, name, proto in sorted(self.declarations):
      digest.update(cls + b'\0' + name.encode('utf-8') + b'\0'
                    + proto.encode('utf-8') + b'\0')
    return digest.hexdigest()


def _canonical_type_descriptor(descriptor: bytes, plan) -> bytes:
  """把 source 形态的类型描述符归一成 canonical（数组递归）。"""
  if not descriptor:
    return descriptor
  if descriptor.startswith(b'['):
    return b'[' + _canonical_type_descriptor(descriptor[1:], plan)
  if descriptor.startswith(b'L') and descriptor.endswith(b';'):
    body = descriptor[1:-1]
    prefix = plan.source_slash + b'/'
    if body.startswith(prefix):
      rel = body[len(prefix):]
      canonical = plan.source_to_canonical.get(rel)
      if canonical is not None:
        return b'L' + canonical + b';'
    return descriptor
  return descriptor


def _canonical_class_descriptor(descriptor: bytes, plan) -> bytes:
  if descriptor.startswith(b'L') and descriptor.endswith(b';'):
    return _canonical_type_descriptor(descriptor, plan)
  return descriptor


def _proto_descriptor(image, proto_idx: int, plan) -> str:
  """canonical 形态的 proto 描述符，例如 `(ILjava/lang/String;)V`。"""
  _shorty, return_idx, params_off = image.protos[proto_idx]
  params = image.read_type_list(params_off) if params_off else []
  args = ''.join(
    _canonical_type_descriptor(image.type_descriptor(idx), plan).decode('utf-8', 'replace')
    for idx in params)
  ret = _canonical_type_descriptor(
    image.type_descriptor(return_idx), plan).decode('utf-8', 'replace')
  return '(' + args + ')' + ret


def _canonicalize_plan_for_source(source_namespace: str):
  """给“已经 mapped 的 dex”做反推用的最小 plan（只覆盖框架类清单）。"""
  namespace = validate_namespace(source_namespace)
  source = namespace.replace('.', '/').encode()
  source_to_canonical = {}
  for rel in class_map.framework_classes():
    source_rel = (rel if class_map.is_canonical(namespace)
                  else class_map.map_relative(namespace, rel))
    source_to_canonical[source_rel.encode()] = rel.encode()
  for package in class_map.framework_packages():
    for generated in ('R', 'BuildConfig'):
      rel = package + '/' + generated
      source_rel = (rel if class_map.is_canonical(namespace)
                    else class_map.map_relative(namespace, rel))
      source_to_canonical[source_rel.encode()] = rel.encode()
  plan = type('_CanonicalPlan', (), {})()
  plan.source_slash = source
  plan.source_to_canonical = source_to_canonical
  return plan


def _canonical_descriptor_for_source(descriptor: bytes, source_plan) -> bytes:
  return _canonical_class_descriptor(descriptor, source_plan)


def native_method_declarations(data: bytes, methods, *, source_namespace=None):
  """从 framework dex 的 ACC_NATIVE 声明派生 canonical 声明集合。

  返回 `[(class_descriptor_bytes, canonical_name, proto_descriptor_str), ...]`。
  支持 canonical dex 与已按 P4 改写过（name 是 mapped 值）的 dex；后者用
  `methods` 的值反查 canonical 名（同一份映射的重复执行是幂等的）。
  """
  methods = dict(methods or {})
  if not methods:
    return []
  reverse = {mapped: canonical for canonical, mapped in methods.items()}
  image = _DexImage(data)
  source = source_namespace or detect_namespace(data, 'framework')
  if not source:
    raise DexNamespaceError('cannot detect framework namespace for native declarations')
  source_plan = _canonicalize_plan_for_source(source)
  proto_cache = {}
  class_cache = {}
  result = set()
  for class_idx, _access, _super, _ifaces, _src, _ann, class_data_off, _values in image.class_defs:
    if not class_data_off:
      continue
    descriptor = image.type_descriptor(class_idx)
    canonical_desc = _canonical_descriptor_for_source(descriptor, source_plan)
    if canonical_desc == descriptor and not class_map.is_canonical(source):
      # 反推不到（新类/非框架类）：不做猜测，交给调用方/闸门报缺失。
      continue
    body = canonical_desc[1:-1] if canonical_desc.startswith(b'L') else b''
    framework_prefix = b'qing/albatross/'
    rel = body[len(framework_prefix):] if body.startswith(framework_prefix) else body
    if not class_map.is_framework_relative(rel.decode('utf-8', 'replace')):
      continue
    class_data = image.read_class_data(class_data_off)
    for group in ('direct_methods', 'virtual_methods'):
      for method_idx, access, _code_off in class_data[group]:
        if not (access & ACC_NATIVE):
          continue
        _cls, proto_idx, name_idx = image.methods[method_idx]
        raw_name = image.string(name_idx).decode('utf-8', 'replace')
        if raw_name in methods:
          canonical_name, mapped_name = raw_name, methods[raw_name]
        elif raw_name in reverse:
          canonical_name, mapped_name = reverse[raw_name], raw_name
        else:
          continue
        if canonical_name in KEEP_CANONICAL_NATIVE_METHODS:
          continue
        _ = mapped_name
        proto = proto_cache.get(proto_idx)
        if proto is None:
          proto = _proto_descriptor(image, proto_idx, source_plan)
          proto_cache[proto_idx] = proto
        result.add((canonical_desc, canonical_name, proto))
  return sorted(result)


def native_method_stats(data: bytes, methods, *, source_namespace=None):
  """统计 framework dex 里的 ACC_NATIVE 方法数与被识别为 canonical/mapped 的声明数。

  返回 `(native_count, declared_count)`。用途：`--no-java-build` 复用既有 dex 时，
  native_count>0 而 declared_count==0 说明它的 native 方法名既不是 canonical、也不是
  本映射里的 mapped 值 —— 已被**别的 seed/mapping** 改写（静默沿用旧方法名会
  运行期 NoSuchMethodError），调用方必须 fail-closed。
  """
  methods = dict(methods or {})
  if not methods:
    return 0, 0
  reverse = {mapped: canonical for canonical, mapped in methods.items()}
  image = _DexImage(data)
  source = source_namespace or detect_namespace(data, 'framework')
  if not source:
    return 0, 0
  native_count = 0
  declared = 0
  for class_idx, _access, _super, _ifaces, _src, _ann, class_data_off, _values in image.class_defs:
    if not class_data_off:
      continue
    class_data = image.read_class_data(class_data_off)
    for group in ('direct_methods', 'virtual_methods'):
      for method_idx, access, _code_off in class_data[group]:
        if not (access & ACC_NATIVE):
          continue
        _ = class_idx
        native_count += 1
        _cls, _proto_idx, name_idx = image.methods[method_idx]
        raw_name = image.string(name_idx).decode('utf-8', 'replace')
        if raw_name in methods or raw_name in reverse:
          declared += 1
  return native_count, declared


def dex_needs_native_method_rewrite(data: bytes, native_plan, *, kind='framework',
                                    source_namespace=None) -> bool:
  """dex 里是否还有 canonical 形态的 P4 声明/引用（已改写则为 False）。"""
  if not native_plan:
    return False
  image = _DexImage(data)
  source = source_namespace or detect_namespace(data, kind)
  if not source:
    return False
  source_plan = _canonicalize_plan_for_source(source)
  decl = native_plan.declarations
  decl_classes = {cls for cls, _name, _proto in decl}
  decl_names = {name for _cls, name, _proto in decl}
  class_cache = {}
  proto_cache = {}
  for class_idx, proto_idx, name_idx in image.methods:
    raw_name = image.string(name_idx).decode('utf-8', 'replace')
    if raw_name not in decl_names:
      continue
    canonical_desc = class_cache.get(class_idx)
    if canonical_desc is None:
      canonical_desc = _canonical_descriptor_for_source(
        image.type_descriptor(class_idx), source_plan)
      class_cache[class_idx] = canonical_desc
    if canonical_desc not in decl_classes:
      continue
    proto = proto_cache.get(proto_idx)
    if proto is None:
      proto = _proto_descriptor(image, proto_idx, source_plan)
      proto_cache[proto_idx] = proto
    if (canonical_desc, raw_name, proto) in decl:
      return True
  return False


def artifact_needs_native_method_rewrite(input_path, native_plan, *, kind='framework',
                                         source_namespace=None) -> bool:
  """raw dex / zip 里是否还有 canonical 形态的 P4 声明/引用。"""
  if not native_plan:
    return False
  with open(input_path, 'rb') as fp:
    data = fp.read()
  datas = _read_artifact_datas(data)
  source = source_namespace
  if not source:
    for dex in datas:
      source = detect_namespace(dex, kind)
      if source:
        break
  if not source:
    return False
  return any(dex_needs_native_method_rewrite(dex, native_plan, kind=kind,
                                             source_namespace=source)
             for dex in datas)


def assert_reusable_p4_source(data: bytes, methods, *, source_namespace=None,
                              label='dex') -> None:
  """`--no-java-build` 复用既有 dex 前的 fail-closed 判据：

  该 dex 的 ACC_NATIVE 方法名必须是 canonical（待本次改写）或本映射的 mapped 值
  （同一 seed 的幂等重跑）。`native_count>0` 但一条声明都识别不出 ⇒ 已被别的
  seed/mapping 改写过，必须拒绝（否则并集非空会让旧 dex 原样写回，运行期
  NoSuchMethodError）。审核 2026-11-24 P0。
  """
  methods = dict(methods or {})
  if not methods:
    return
  source = source_namespace or detect_namespace(data, 'framework')
  native_count, declared = native_method_stats(data, methods, source_namespace=source)
  if native_count > 0 and declared == 0:
    raise DexNamespaceError(
      f'{label}: its native methods match neither canonical names nor this seed\'s '
      f'mapped names — the dex was rewritten with a DIFFERENT P4 mapping/seed; '
      f'rebuild it from the APK (drop --no-java-build) or refresh the resource')


def _looks_like_p4_mapped_name(name: str) -> bool:
  """是否为 P4 生成器的 mapped 形态（`m` + 8 位小写字母/数字）。"""
  return (len(name) == 9 and name.startswith('m')
          and all('a' <= c <= 'z' or '0' <= c <= '9' for c in name[1:]))


def _foreign_native_mapping_problems(image, native_plan, source_plan):
  """逐条声明判断：本 dex 里该 (class, proto) 下存在 canonical 名或本 plan 的
  mapped 名时放行；否则只有出现**另一个 P4 生成形态**的名字才判 foreign。

  consumer dex（插件）只有 method_id 引用，拿不到声明侧的 ACC_NATIVE；同
  class+proto 可能合法存在普通重载（例如 `Albatross.hookClass(Class)` 与
  native `unBackupHookerFieldNative(Class)` 同签名）。因此不能把任意陌生名字
  都当 foreign；本工具链的 foreign seed 产物使用 `m[a-z0-9]{8}` 形态，可以
  按这个形态识别操作层面的 seed/mapping 错配。
  """
  decl = native_plan.declarations
  if not decl or not native_plan.methods:
    return []
  decl_classes = {cls for cls, _name, _proto in decl}
  # 收集本 dex 里声明类的方法名：(canonical_class, proto) -> 名字集合
  present = {}
  class_cache = {}
  proto_cache = {}
  for method_idx, (class_idx, proto_idx, name_idx) in enumerate(image.methods):
    canonical_desc = class_cache.get(class_idx)
    if canonical_desc is None:
      canonical_desc = _canonical_descriptor_for_source(
        image.type_descriptor(class_idx), source_plan)
      class_cache[class_idx] = canonical_desc
    if canonical_desc not in decl_classes:
      continue
    proto = proto_cache.get(proto_idx)
    if proto is None:
      proto = _proto_descriptor(image, proto_idx, source_plan)
      proto_cache[proto_idx] = proto
    present.setdefault((canonical_desc, proto), set()).add(
      image.string(name_idx).decode('utf-8', 'replace'))
  problems = []
  known_names = set(native_plan.methods) | set(native_plan.methods.values())
  for cls, name, proto in decl:
    names = present.get((cls, proto))
    if names is None:
      # 本 dex 这个 class+proto 下没有任何方法：声明可能属于另一个 dex/版本，跳过。
      continue
    mapped = native_plan.methods.get(name)
    if name in names or (mapped is not None and mapped in names):
      continue
    foreign_names = sorted(
      candidate for candidate in names
      if candidate not in known_names and _looks_like_p4_mapped_name(candidate))
    if not foreign_names:
      continue
    problems.append(
      f'{cls.decode("utf-8", "replace")} {name}{proto} is neither the canonical '
      f'name nor this plan\'s mapped name (found {foreign_names[0]!r}; foreign P4 '
      f'mapping / different seed)')
  return problems


def assert_native_method_mapping_consistent(data: bytes, native_plan, *, kind='framework',
                                            source_namespace=None) -> None:
  """fail-closed：拒绝"已被别的 P4 映射改写过的 dex"。

  在 `rewrite_dex` / `rewrite_artifact` / `prepare_artifact` 的"source==target 且
  不需要改写"短路之前调用。没有声明集合（调用方只给了 methods）时无法判定，保持旧行为。
  """
  if not native_plan or not native_plan.declarations:
    return
  image = _DexImage(data)
  source = source_namespace or detect_namespace(data, kind)
  if not source:
    return
  source_plan = _canonicalize_plan_for_source(source)
  problems = _foreign_native_mapping_problems(image, native_plan, source_plan)
  if problems:
    raise DexNamespaceError(
      'dex carries a foreign P4 native-method mapping (different seed?): '
      + '; '.join(problems[:3]))


def verify_native_method_rewrite(data: bytes, native_plan, *, kind='framework',
                                 source_namespace=None) -> None:
  """校验 P4 结果（fail-closed）：声明已改名、引用已改名、校准夹具仍相邻。"""
  if not native_plan:
    return
  image = _DexImage(data)
  source = source_namespace or detect_namespace(data, kind)
  if not source:
    raise DexNamespaceError('cannot detect namespace while verifying P4 rewrite')
  source_plan = _canonicalize_plan_for_source(source)
  decl = native_plan.declarations
  decl_classes = {cls for cls, _name, _proto in decl}
  decl_names = {name for _cls, name, _proto in decl}
  class_cache = {}
  proto_cache = {}
  problems = []
  for method_idx, (class_idx, proto_idx, name_idx) in enumerate(image.methods):
    raw_name = image.string(name_idx).decode('utf-8', 'replace')
    canonical_desc = class_cache.get(class_idx)
    if canonical_desc is None:
      canonical_desc = _canonical_descriptor_for_source(
        image.type_descriptor(class_idx), source_plan)
      class_cache[class_idx] = canonical_desc
    if canonical_desc not in decl_classes:
      continue
    canonical = native_plan.reverse.get(raw_name)
    if canonical is not None and canonical in decl_names:
      # 已经是 mapped 名：核对映射值确实属于这条声明（proto 也必须是声明之一）。
      proto = proto_cache.get(proto_idx)
      if proto is None:
        proto = _proto_descriptor(image, proto_idx, source_plan)
        proto_cache[proto_idx] = proto
      if (canonical_desc, canonical, proto) not in decl:
        problems.append(
          f'method_id {method_idx} uses mapped name {raw_name!r} that does not match '
          f'a native declaration ({canonical_desc!r}, {canonical!r}, {proto!r})')
      continue
    if raw_name not in decl_names:
      continue
    proto = proto_cache.get(proto_idx)
    if proto is None:
      proto = _proto_descriptor(image, proto_idx, source_plan)
      proto_cache[proto_idx] = proto
    if (canonical_desc, raw_name, proto) in decl:
      problems.append(
        f'canonical native method name still present: '
        f'{canonical_desc!r} {raw_name}{proto}')
  # 校准夹具：同一 class 里两个 method_id 必须相邻（ArtMethod::method_size 标定）。
  keep_idx = {}
  for class_idx, _access, _super, _ifaces, _src, _ann, class_data_off, _values in image.class_defs:
    if not class_data_off:
      continue
    class_data = image.read_class_data(class_data_off)
    for group in ('direct_methods', 'virtual_methods'):
      for method_idx, access, _code_off in class_data[group]:
        if not (access & ACC_NATIVE):
          continue
        _cls, _proto_idx, name_idx = image.methods[method_idx]
        name = image.string(name_idx).decode('utf-8', 'replace')
        if name in KEEP_CANONICAL_NATIVE_METHODS:
          keep_idx[name] = method_idx
  if len(keep_idx) == 2:
    values = sorted(keep_idx.values())
    if values[1] - values[0] != 1:
      problems.append(
        'initMethodNative/initFieldOffsetNative are not adjacent in method_ids '
        f'({values}); ArtMethod::method_size calibration would break')
  if problems:
    raise DexNamespaceError('P4 native method rewrite verification failed: '
                            + '; '.join(problems[:5]))


def validate_namespace(namespace) -> str:
  """校验并规范化命名空间（规则同 apply_namespace.validate_namespace）。"""
  value = str(namespace or '').strip().strip('.')
  if not value:
    raise DexNamespaceError('namespace is empty')
  if len(value) > MAX_NAMESPACE_LEN:
    raise DexNamespaceError(
      f'namespace {value!r} is too long ({len(value)} > {MAX_NAMESPACE_LEN}); '
      'albatross_server 的 system_init_class[80] / albatross_class_name[64] 定长缓冲')
  if not NAMESPACE_RE.match(value):
    raise DexNamespaceError(
      f'invalid namespace {value!r}: expect ^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)?$ '
      '(at most two segments, lowercase)')
  root = value.split('.', 1)[0]
  if root in RESERVED_ROOTS:
    raise DexNamespaceError(
      f'invalid namespace {value!r}: first segment {root!r} is a reserved package root '
      f'({", ".join(sorted(RESERVED_ROOTS))})')
  return value


def random_namespace(seed=None) -> str:
  """生成两段随机命名空间（`--namespace-seed` 可复现）。"""
  rng = random.Random(seed) if seed is not None else secrets.SystemRandom()

  def seg():
    length = rng.randint(5, 8)
    return rng.choice('abcdefghijklmnopqrstuvwxyz') + ''.join(
      rng.choice('abcdefghijklmnopqrstuvwxyz0123456789') for _ in range(length - 1))

  return validate_namespace(f'{seg()}.{seg()}')


def slash_form(namespace: str) -> str:
  return namespace.replace('.', '/')


def underscore_form(namespace: str) -> str:
  """JNI 符号里的包前缀：先把 `_` 转义成 `_1`，再把 `.` 换成 `_`（顺序不能反）。"""
  return namespace.replace('_', '_1').replace('.', '_')


def is_framework_subpackage(subpackage: str) -> bool:
  return subpackage in FRAMEWORK_SUBPACKAGE_SET


def dotted_class_name_to_descriptor(name: str) -> str:
  return 'L' + name.replace('.', '/') + ';'


def descriptor_to_dotted_class_name(descriptor: str) -> str:
  body = descriptor
  while body.startswith('['):
    body = body[1:]
  if body.startswith('L') and body.endswith(';'):
    body = body[1:-1]
  return body.replace('/', '.')


# ---------------------------------------------------------------------------
# Modified UTF-8（dex 字符串）
#
# dex 里字符串按 MUTF-8 存：U+0000 编成 C0 80，增补字符编成两个 3 字节序列
# （代理对）。ART 比较字符串时解成 UTF-16 code unit 再比（utf-inl.h），
# 所以排序键必须是 code unit 序列，不能直接用字节。
# ---------------------------------------------------------------------------
def mutf8_code_units(payload: bytes) -> tuple:
  units = []
  i = 0
  n = len(payload)
  while i < n:
    b = payload[i]
    if b < 0x80:
      units.append(b)
      i += 1
    elif (b & 0xE0) == 0xC0:
      units.append(((b & 0x1F) << 6) | (payload[i + 1] & 0x3F))
      i += 2
    elif (b & 0xF0) == 0xE0:
      units.append(((b & 0x0F) << 12) | ((payload[i + 1] & 0x3F) << 6) | (payload[i + 2] & 0x3F))
      i += 3
    elif (b & 0xF8) == 0xF0:
      code_point = ((b & 0x07) << 18) | ((payload[i + 1] & 0x3F) << 12) \
        | ((payload[i + 2] & 0x3F) << 6) | (payload[i + 3] & 0x3F)
      units.append(((code_point >> 10) + 0xD7C0) & 0xFFFF)
      units.append(((code_point & 0x03FF) + 0xDC00) & 0xFFFF)
      i += 4
    else:
      raise DexNamespaceError(f'invalid MUTF-8 byte 0x{b:02x} at {i}')
  return tuple(units)


def mutf8_utf16_length(payload: bytes) -> int:
  return len(mutf8_code_units(payload))


# ---------------------------------------------------------------------------
# LEB128
# ---------------------------------------------------------------------------
def read_uleb(data: bytes, offset: int):
  result = 0
  shift = 0
  pos = offset
  while True:
    if pos >= len(data):
      raise DexNamespaceError(f'uleb128 out of bounds at {offset}')
    byte = data[pos]
    pos += 1
    result |= (byte & 0x7F) << shift
    if (byte & 0x80) == 0:
      return result, pos
    shift += 7
    if shift > 35:
      raise DexNamespaceError(f'uleb128 too long at {offset}')


def read_sleb(data: bytes, offset: int):
  result = 0
  shift = 0
  pos = offset
  while True:
    if pos >= len(data):
      raise DexNamespaceError(f'sleb128 out of bounds at {offset}')
    byte = data[pos]
    pos += 1
    result |= (byte & 0x7F) << shift
    shift += 7
    if (byte & 0x80) == 0:
      if byte & 0x40:
        result -= 1 << shift
      return result, pos
    if shift > 35:
      raise DexNamespaceError(f'sleb128 too long at {offset}')


def encode_uleb(value: int) -> bytes:
  if value < 0:
    raise DexNamespaceError(f'uleb128 requires a non-negative value, got {value}')
  out = bytearray()
  while True:
    byte = value & 0x7F
    value >>= 7
    if value:
      out.append(byte | 0x80)
    else:
      out.append(byte)
      return bytes(out)


def encode_sleb(value: int) -> bytes:
  out = bytearray()
  more = True
  while more:
    byte = value & 0x7F
    value >>= 7
    if (value == 0 and (byte & 0x40) == 0) or (value == -1 and (byte & 0x40) != 0):
      more = False
    else:
      byte |= 0x80
    out.append(byte)
  return bytes(out)


class _Sink:
  __slots__ = ('buf',)

  def __init__(self):
    self.buf = bytearray()

  def __len__(self):
    return len(self.buf)

  def raw(self, data: bytes):
    self.buf += data

  def u8(self, value: int):
    self.buf.append(value & 0xFF)

  def u16(self, value: int):
    if not 0 <= value <= 0xFFFF:
      raise DexNamespaceError(f'u16 overflow: {value}')
    self.buf += struct.pack('<H', value)

  def u32(self, value: int):
    if not 0 <= value <= 0xFFFFFFFF:
      raise DexNamespaceError(f'u32 overflow: {value}')
    self.buf += struct.pack('<I', value)

  def uleb(self, value: int):
    self.buf += encode_uleb(value)

  def sleb(self, value: int):
    self.buf += encode_sleb(value)

  def align(self, alignment: int):
    while len(self.buf) % alignment:
      self.buf.append(0)


# ---------------------------------------------------------------------------
# dex 结构与常量
# ---------------------------------------------------------------------------
DEX_MAGIC = b'dex\n'
HEADER_SIZE = 0x70
ENDIAN_TAG = 0x12345678
NO_INDEX = 0xFFFFFFFF

K_HEADER_ITEM = 0x0000
K_STRING_ID_ITEM = 0x0001
K_TYPE_ID_ITEM = 0x0002
K_PROTO_ID_ITEM = 0x0003
K_FIELD_ID_ITEM = 0x0004
K_METHOD_ID_ITEM = 0x0005
K_CLASS_DEF_ITEM = 0x0006
K_CALL_SITE_ID_ITEM = 0x0007
K_METHOD_HANDLE_ITEM = 0x0008
K_MAP_LIST = 0x1000
K_TYPE_LIST = 0x1001
K_ANNOTATION_SET_REF_LIST = 0x1002
K_ANNOTATION_SET_ITEM = 0x1003
K_CLASS_DATA_ITEM = 0x2000
K_CODE_ITEM = 0x2001
K_STRING_DATA_ITEM = 0x2002
K_DEBUG_INFO_ITEM = 0x2003
K_ANNOTATION_ITEM = 0x2004
K_ENCODED_ARRAY_ITEM = 0x2005
K_ANNOTATIONS_DIRECTORY_ITEM = 0x2006
K_HIDDENAPI_CLASS_DATA_ITEM = 0xF000

# 数据项对齐要求（dex 规范 "Alignment" 列）。
ALIGNMENT = {
  K_STRING_DATA_ITEM: 1,
  K_TYPE_LIST: 4,
  K_ANNOTATION_SET_REF_LIST: 4,
  K_ANNOTATION_SET_ITEM: 4,
  K_ANNOTATIONS_DIRECTORY_ITEM: 4,
  K_DEBUG_INFO_ITEM: 1,
  K_CODE_ITEM: 4,
  K_CLASS_DATA_ITEM: 1,
  K_ANNOTATION_ITEM: 1,
  K_ENCODED_ARRAY_ITEM: 1,
  K_MAP_LIST: 4,
}

TABLE_ALIGNMENT = {
  K_STRING_ID_ITEM: 4,
  K_TYPE_ID_ITEM: 4,
  K_PROTO_ID_ITEM: 4,
  K_FIELD_ID_ITEM: 4,
  K_METHOD_ID_ITEM: 4,
  K_CLASS_DEF_ITEM: 4,
  K_CALL_SITE_ID_ITEM: 4,
  K_METHOD_HANDLE_ITEM: 4,
}


# ---------------------------------------------------------------------------
# 指令格式表（dex 035-039）
#
# 只需要"每条指令多长"和"索引字段在哪个 u16 槽"，不需要语义。索引字段一律
# 占整 16 位槽（31c 占两个槽 = u32），因此就地替换即可，指令长度不变。
# 布局依据：art/libdexfile/dex/dex_instruction-inl.h（45cc/4rcc 的 method 索引
# 在 Fetch16(1)，proto 索引在 Fetch16(3)；payload 结构见 dex_file_structs.h）。
# ---------------------------------------------------------------------------
_FORMAT_UNITS = {
  '10x': 1, '12x': 1, '11n': 1, '11x': 1, '10t': 1,
  '20t': 2, '22x': 2, '21t': 2, '21s': 2, '21h': 2, '21c': 2,
  '23x': 2, '22b': 2, '22t': 2, '22s': 2, '22c': 2,
  '32x': 3, '30t': 3, '31t': 3, '31i': 3, '31c': 3, '35c': 3, '3rc': 3,
  '45cc': 4, '4rcc': 4, '51l': 5,
}


def _build_opcode_table():
  table = ['10x'] * 256

  def assign(start, end, fmt):
    for op in range(start, end + 1):
      table[op] = fmt

  assign(0x01, 0x01, '12x')
  assign(0x02, 0x02, '22x')
  assign(0x03, 0x03, '32x')
  assign(0x04, 0x04, '12x')
  assign(0x05, 0x05, '22x')
  assign(0x06, 0x06, '32x')
  assign(0x07, 0x07, '12x')
  assign(0x08, 0x08, '22x')
  assign(0x09, 0x09, '32x')
  assign(0x0A, 0x0D, '11x')
  table[0x0E] = '10x'
  assign(0x0F, 0x11, '11x')
  table[0x12] = '11n'
  table[0x13] = '21s'
  table[0x14] = '31i'
  table[0x15] = '21h'
  table[0x16] = '21s'
  table[0x17] = '31i'
  table[0x18] = '51l'
  table[0x19] = '21h'
  table[0x1A] = '21c'
  table[0x1B] = '31c'
  table[0x1C] = '21c'
  assign(0x1D, 0x1E, '11x')
  table[0x1F] = '21c'
  table[0x20] = '22c'
  table[0x21] = '12x'
  table[0x22] = '21c'
  table[0x23] = '22c'
  table[0x24] = '35c'
  table[0x25] = '3rc'
  table[0x26] = '31t'
  table[0x27] = '11x'
  table[0x28] = '10t'
  table[0x29] = '20t'
  table[0x2A] = '30t'
  table[0x2B] = '31t'
  table[0x2C] = '31t'
  assign(0x2D, 0x31, '23x')
  assign(0x32, 0x37, '22t')
  assign(0x38, 0x3D, '21t')
  assign(0x44, 0x51, '23x')
  assign(0x52, 0x5F, '22c')
  assign(0x60, 0x6D, '21c')
  assign(0x6E, 0x72, '35c')
  assign(0x74, 0x78, '3rc')
  assign(0x7B, 0x8F, '12x')
  assign(0x90, 0xAF, '23x')
  assign(0xB0, 0xCF, '12x')
  assign(0xD0, 0xD7, '22s')
  assign(0xD8, 0xE2, '22b')
  table[0xFA] = '45cc'
  table[0xFB] = '4rcc'
  table[0xFC] = '35c'
  table[0xFD] = '3rc'
  table[0xFE] = '21c'
  table[0xFF] = '21c'
  return tuple(table)


OPCODE_FORMAT = _build_opcode_table()

_STRING = 'string'
_TYPE = 'type'
_FIELD = 'field'
_METHOD = 'method'
_PROTO = 'proto'
_CALL_SITE = 'call_site'
_METHOD_HANDLE = 'method_handle'


def _build_index_table():
  """opcode -> ((槽号, 索引类别, 位宽), ...)。位宽 16 的字段重排后必须 < 0x10000。"""
  table = {}
  table[0x1A] = ((1, _STRING, 16),)
  table[0x1B] = ((1, _STRING, 32),)
  for op in (0x1C, 0x1F, 0x22, 0x20, 0x23, 0x24, 0x25):
    table[op] = ((1, _TYPE, 16),)
  for op in range(0x52, 0x60):
    table[op] = ((1, _FIELD, 16),)
  for op in range(0x60, 0x6E):
    table[op] = ((1, _FIELD, 16),)
  for op in range(0x6E, 0x73):
    table[op] = ((1, _METHOD, 16),)
  for op in range(0x74, 0x79):
    table[op] = ((1, _METHOD, 16),)
  table[0xFA] = ((1, _METHOD, 16), (3, _PROTO, 16))
  table[0xFB] = ((1, _METHOD, 16), (3, _PROTO, 16))
  table[0xFC] = ((1, _CALL_SITE, 16),)
  table[0xFD] = ((1, _CALL_SITE, 16),)
  table[0xFE] = ((1, _METHOD_HANDLE, 16),)
  table[0xFF] = ((1, _PROTO, 16),)
  return table


INDEX_REFS = _build_index_table()

# encoded_value 的 value_type -> 索引类别（其余类型是标量，无索引）。
VALUE_BYTE = 0x00
VALUE_SHORT = 0x02
VALUE_CHAR = 0x03
VALUE_INT = 0x04
VALUE_LONG = 0x06
VALUE_FLOAT = 0x10
VALUE_DOUBLE = 0x11
VALUE_METHOD_TYPE = 0x15
VALUE_METHOD_HANDLE = 0x16
VALUE_STRING = 0x17
VALUE_TYPE = 0x18
VALUE_FIELD = 0x19
VALUE_METHOD = 0x1A
VALUE_ENUM = 0x1B
VALUE_ARRAY = 0x1C
VALUE_ANNOTATION = 0x1D
VALUE_NULL = 0x1E
VALUE_BOOLEAN = 0x1F

VALUE_INDEX_KIND = {
  VALUE_METHOD_TYPE: _PROTO,
  VALUE_METHOD_HANDLE: _METHOD_HANDLE,
  VALUE_STRING: _STRING,
  VALUE_TYPE: _TYPE,
  VALUE_FIELD: _FIELD,
  VALUE_METHOD: _METHOD,
  VALUE_ENUM: _FIELD,
}


# ---------------------------------------------------------------------------
# 输入 dex 的只读视图
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class DexSummary:
  version: int
  file_size: int
  strings: int
  types: int
  protos: int
  fields: int
  methods: int
  class_defs: int
  call_sites: int
  method_handles: int

  def as_dict(self) -> dict:
    return {
      'version': self.version, 'file_size': self.file_size, 'strings': self.strings,
      'types': self.types, 'protos': self.protos, 'fields': self.fields,
      'methods': self.methods, 'class_defs': self.class_defs,
      'call_sites': self.call_sites, 'method_handles': self.method_handles,
    }


class _DexImage:
  """解析 dex 头与各索引表；数据项按 offset 懒解析。"""

  def __init__(self, data: bytes):
    if len(data) < HEADER_SIZE or data[:4] != DEX_MAGIC:
      raise DexNamespaceError('not a raw dex file (missing dex\\n magic)')
    self.data = data
    version = data[4:7]
    if version not in (b'035', b'036', b'037', b'038', b'039'):
      raise DexNamespaceError(f'unsupported dex version {version.decode("ascii", "replace")!r}')
    self.version = int(version)
    (self.checksum, self.signature, self.file_size, self.header_size, self.endian_tag,
     self.link_size, self.link_off, self.map_off,
     self.string_ids_size, self.string_ids_off,
     self.type_ids_size, self.type_ids_off,
     self.proto_ids_size, self.proto_ids_off,
     self.field_ids_size, self.field_ids_off,
     self.method_ids_size, self.method_ids_off,
     self.class_defs_size, self.class_defs_off,
     self.data_size, self.data_off) = \
      struct.unpack_from('<I20s20I', data, 8)
    if self.header_size != HEADER_SIZE:
      raise DexNamespaceError(f'unexpected header_size {self.header_size}')
    if self.endian_tag != ENDIAN_TAG:
      raise DexNamespaceError('unsupported endianness (endian_tag != 0x12345678)')
    if self.file_size != len(data):
      raise DexNamespaceError(f'header file_size {self.file_size} != actual {len(data)}')
    self._check_section('string_ids', self.string_ids_off, self.string_ids_size, 4)
    self._check_section('type_ids', self.type_ids_off, self.type_ids_size, 4)
    self._check_section('proto_ids', self.proto_ids_off, self.proto_ids_size, 12)
    self._check_section('field_ids', self.field_ids_off, self.field_ids_size, 8)
    self._check_section('method_ids', self.method_ids_off, self.method_ids_size, 8)
    self._check_section('class_defs', self.class_defs_off, self.class_defs_size, 32)
    if self.data_off + self.data_size > len(data):
      raise DexNamespaceError('data section runs past end of file')
    (self.call_sites_size, self.call_sites_off,
     self.method_handles_size, self.method_handles_off) = self._read_optional_tables()
    self._check_section('call_site_ids', self.call_sites_off, self.call_sites_size, 4)
    self._check_section('method_handles', self.method_handles_off, self.method_handles_size, 8)
    self._string_offsets = None

  def _check_section(self, name, offset, size, item_size):
    if size == 0:
      return
    if offset == 0 or offset % 4:
      raise DexNamespaceError(f'{name} section offset {offset} is not 4-byte aligned')
    if offset + size * item_size > len(self.data):
      raise DexNamespaceError(f'{name} section runs past end of file')

  def _read_optional_tables(self):
    call_sites_size = call_sites_off = method_handles_size = method_handles_off = 0
    offset = self.map_off
    if offset == 0:
      return call_sites_size, call_sites_off, method_handles_size, method_handles_off
    if offset + 4 > len(self.data):
      raise DexNamespaceError('map_list offset out of bounds')
    count = struct.unpack_from('<I', self.data, offset)[0]
    if offset + 4 + count * 12 > len(self.data):
      raise DexNamespaceError('map_list runs past end of file')
    for i in range(count):
      item_type, _unused, size, item_off = struct.unpack_from('<HHII', self.data, offset + 4 + i * 12)
      if item_type == K_CALL_SITE_ID_ITEM:
        call_sites_size, call_sites_off = size, item_off
      elif item_type == K_METHOD_HANDLE_ITEM:
        method_handles_size, method_handles_off = size, item_off
      elif item_type == K_HIDDENAPI_CLASS_DATA_ITEM:
        raise DexNamespaceError(
          'dex contains hiddenapi_class_data_item; it is keyed on class_defs order and '
          'cannot be rebuilt safely (rebuild this dex without hiddenapi flags)')
    return call_sites_size, call_sites_off, method_handles_size, method_handles_off

  # --- 索引表 -----------------------------------------------------------
  @property
  def string_offsets(self):
    if self._string_offsets is None:
      self._string_offsets = [
        struct.unpack_from('<I', self.data, self.string_ids_off + i * 4)[0]
        for i in range(self.string_ids_size)
      ]
    return self._string_offsets

  def read_string_payload(self, offset):
    """返回 (payload, utf16_length, next_offset)；payload 不含长度前缀与结尾 0。"""
    length, pos = read_uleb(self.data, offset)
    end = self.data.find(b'\x00', pos)
    if end < 0:
      raise DexNamespaceError(f'unterminated string_data_item at {offset}')
    return self.data[pos:end], length, end + 1

  @property
  def strings(self):
    if not hasattr(self, '_strings'):
      self._strings = [self.read_string_payload(off)[0] for off in self.string_offsets]
    return self._strings

  def string(self, index: int) -> bytes:
    if not 0 <= index < self.string_ids_size:
      raise DexNamespaceError(f'string index {index} out of range')
    # 只在真的遍历整张表时才物化 `strings`。探测命名空间/按 type 取描述符是
    # 随机读：以前这里会触发 `strings` 把全部 19000+ 条字符串都解出来，
    # detect_namespace 因此在 app_agent.dex 上要 15ms（真正用到的只有 ~1800 条）。
    strings = getattr(self, '_strings', None)
    if strings is not None:
      return strings[index]
    offset = struct.unpack_from('<I', self.data, self.string_ids_off + index * 4)[0]
    return self.read_string_payload(offset)[0]

  @property
  def type_descriptors(self):
    if not hasattr(self, '_types'):
      self._types = []
      for i in range(self.type_ids_size):
        index = struct.unpack_from('<I', self.data, self.type_ids_off + i * 4)[0]
        self._types.append(self.string(index))
    return self._types

  def type_descriptor(self, index: int) -> bytes:
    """按 type index 取描述符 bytes（不触发整张 type 表的物化）。"""
    if not 0 <= index < self.type_ids_size:
      raise DexNamespaceError(f'type index {index} out of range')
    descriptor_idx = struct.unpack_from(
      '<I', self.data, self.type_ids_off + index * 4)[0]
    return self.string(descriptor_idx)

  @property
  def protos(self):
    if not hasattr(self, '_protos'):
      self._protos = [
        struct.unpack_from('<III', self.data, self.proto_ids_off + i * 12)
        for i in range(self.proto_ids_size)
      ]
    return self._protos

  @property
  def fields(self):
    if not hasattr(self, '_fields'):
      self._fields = [
        struct.unpack_from('<HHI', self.data, self.field_ids_off + i * 8)
        for i in range(self.field_ids_size)
      ]
    return self._fields

  @property
  def methods(self):
    if not hasattr(self, '_methods'):
      self._methods = [
        struct.unpack_from('<HHI', self.data, self.method_ids_off + i * 8)
        for i in range(self.method_ids_size)
      ]
    return self._methods

  @property
  def class_defs(self):
    if not hasattr(self, '_class_defs'):
      self._class_defs = [
        struct.unpack_from('<IIIIIIII', self.data, self.class_defs_off + i * 32)
        for i in range(self.class_defs_size)
      ]
    return self._class_defs

  def call_site_offset(self, index: int) -> int:
    return struct.unpack_from('<I', self.data, self.call_sites_off + index * 4)[0]

  def method_handle(self, index: int):
    return struct.unpack_from('<HHHH', self.data, self.method_handles_off + index * 8)

  def summary(self) -> DexSummary:
    return DexSummary(
      version=self.version, file_size=self.file_size, strings=self.string_ids_size,
      types=self.type_ids_size, protos=self.proto_ids_size, fields=self.field_ids_size,
      methods=self.method_ids_size, class_defs=self.class_defs_size,
      call_sites=self.call_sites_size, method_handles=self.method_handles_size)

  # --- 数据项读取 -------------------------------------------------------
  def read_type_list(self, offset):
    size = struct.unpack_from('<I', self.data, offset)[0]
    if offset + 4 + size * 2 > len(self.data):
      raise DexNamespaceError(f'type_list at {offset} runs past end of file')
    return list(struct.unpack_from('<%dH' % size, self.data, offset + 4)) if size else []

  def read_class_data(self, offset):
    """返回 dict：static_fields/instance_fields/direct_methods/virtual_methods 列表。"""
    data = self.data
    pos = offset
    sizes = []
    for _ in range(4):
      value, pos = read_uleb(data, pos)
      sizes.append(value)
    static_fields, instance_fields, direct_methods, virtual_methods = sizes
    result = {'static_fields': [], 'instance_fields': [], 'direct_methods': [], 'virtual_methods': []}
    for group, count in (('static_fields', static_fields), ('instance_fields', instance_fields)):
      index = 0
      for _ in range(count):
        diff, pos = read_uleb(data, pos)
        access, pos = read_uleb(data, pos)
        index += diff
        result[group].append((index, access))
    for group, count in (('direct_methods', direct_methods), ('virtual_methods', virtual_methods)):
      index = 0
      for _ in range(count):
        diff, pos = read_uleb(data, pos)
        access, pos = read_uleb(data, pos)
        code_off, pos = read_uleb(data, pos)
        index += diff
        result[group].append((index, access, code_off))
    return result

  def read_annotation_item(self, offset):
    visibility = self.data[offset]
    type_idx, pos = read_uleb(self.data, offset + 1)
    return visibility, type_idx, pos

  def read_annotation_set(self, offset):
    size = struct.unpack_from('<I', self.data, offset)[0]
    if offset + 4 + size * 4 > len(self.data):
      raise DexNamespaceError(f'annotation_set_item at {offset} runs past end of file')
    return list(struct.unpack_from('<%dI' % size, self.data, offset + 4)) if size else []

  read_annotation_set_ref_list = read_annotation_set

  def read_annotations_directory(self, offset):
    class_annotations_off, fields_size, methods_size, params_size = \
      struct.unpack_from('<IIII', self.data, offset)
    pos = offset + 16
    fields = []
    for _ in range(fields_size):
      field_idx, ann_off = struct.unpack_from('<II', self.data, pos)
      fields.append((field_idx, ann_off))
      pos += 8
    methods = []
    for _ in range(methods_size):
      method_idx, ann_off = struct.unpack_from('<II', self.data, pos)
      methods.append((method_idx, ann_off))
      pos += 8
    params = []
    for _ in range(params_size):
      method_idx, ann_off = struct.unpack_from('<II', self.data, pos)
      params.append((method_idx, ann_off))
      pos += 8
    return class_annotations_off, fields, methods, params

  def read_code_item(self, offset):
    registers_size, ins_size, outs_size, tries_size, debug_info_off, insns_size = \
      struct.unpack_from('<HHHHII', self.data, offset)
    insns_off = offset + 16
    if insns_off + insns_size * 2 > len(self.data):
      raise DexNamespaceError(f'code_item at {offset} runs past end of file')
    insns = list(struct.unpack_from('<%dH' % insns_size, self.data, insns_off)) if insns_size else []
    return {
      'offset': offset,
      'registers_size': registers_size,
      'ins_size': ins_size,
      'outs_size': outs_size,
      'tries_size': tries_size,
      'debug_info_off': debug_info_off,
      'insns_size': insns_size,
      'insns': insns,
      'handlers': self._read_handlers(offset, tries_size, insns_size),
    }

  def _read_handlers(self, code_offset, tries_size, insns_size):
    if tries_size == 0:
      return None
    tries_off = code_offset + 16 + insns_size * 2 + (2 if insns_size % 2 else 0)
    list_off = tries_off + tries_size * 8
    if list_off >= len(self.data):
      raise DexNamespaceError(f'code_item at {code_offset} has an invalid handler list')
    count, pos = read_uleb(self.data, list_off)
    handlers = []
    for _ in range(count):
      handler_off = pos - list_off
      size, pos = read_sleb(self.data, pos)
      pairs = []
      for _ in range(abs(size)):
        type_idx, pos = read_uleb(self.data, pos)
        address, pos = read_uleb(self.data, pos)
        pairs.append((type_idx, address))
      catch_all = None
      if size <= 0:
        catch_all, pos = read_uleb(self.data, pos)
      handlers.append((handler_off, size, pairs, catch_all))
    tries = []
    for i in range(tries_size):
      if tries_off + i * 8 + 8 > len(self.data):
        raise DexNamespaceError(f'code_item at {code_offset} has truncated tries')
      start_addr, insn_count, handler_off = struct.unpack_from('<IHH', self.data, tries_off + i * 8)
      tries.append((start_addr, insn_count, handler_off))
    return {'list_off': list_off, 'count': count, 'handlers': handlers, 'tries': tries}

  def read_debug_info(self, offset):
    data = self.data
    line_start, pos = read_uleb(data, offset)
    params_size, pos = read_uleb(data, pos)
    param_names = []
    for _ in range(params_size):
      value, pos = read_uleb(data, pos)
      param_names.append(value)
    ops = []
    while True:
      if pos >= len(data):
        raise DexNamespaceError(f'debug_info at {offset} is truncated (no END_SEQUENCE)')
      op = data[pos]
      pos += 1
      if op == 0x00:
        ops.append((op, None))
        break
      if op == 0x01:
        value, pos = read_uleb(data, pos)
        ops.append((op, value))
      elif op == 0x02:
        value, pos = read_sleb(data, pos)
        ops.append((op, value))
      elif op in (0x03, 0x04):
        reg, pos = read_uleb(data, pos)
        name, pos = read_uleb(data, pos)
        typ, pos = read_uleb(data, pos)
        sig = 0
        if op == 0x04:
          sig, pos = read_uleb(data, pos)
        ops.append((op, (reg, name, typ, sig)))
      elif op in (0x05, 0x06):
        reg, pos = read_uleb(data, pos)
        ops.append((op, reg))
      elif op in (0x07, 0x08):
        ops.append((op, None))
      elif op == 0x09:
        name, pos = read_uleb(data, pos)
        ops.append((op, name))
      else:
        ops.append((op, None))
    return line_start, param_names, ops


# ---------------------------------------------------------------------------
# 字符串改写
# ---------------------------------------------------------------------------
def _framework_token_pattern(source_namespace: str):
  dotted = re.escape(source_namespace.encode('utf-8'))
  slash = re.escape(source_namespace.replace('.', '/').encode('utf-8'))
  under = re.escape(underscore_form(source_namespace).encode('utf-8'))
  if '.' not in source_namespace:
    # 单段命名空间（如 `myns`、`a_b`）的 dotted/slash/underscore 三种形态**重合**：
    # 裸 token 会把 JNI 符号 `Java_myns_core_X` 里的下划线形态当成路径形态，重写成
    # `Java_<目标斜杠形态>_core_X`。用后缀边界把三者区分开（mixed 分支自带 `/`
    # 前瞻，不需要额外边界）。
    # slash 需要真正的分隔符（'/;'）；单独一个 `"myns"` 更可能是包名（dotted）。
    slash = slash + rb'(?=[/;])'
    under = under + rb'(?=[_])'
    dotted_token = dotted + rb'(?=[./$;]|$)'
  else:
    dotted_token = dotted
  return re.compile(
    rb'(?P<mixed>' + dotted + rb'(?=/))'
    rb'|(?P<slash>' + slash + rb')'
    rb'|(?P<under>' + under + rb')|(?P<dotted>' + dotted_token + rb')')


def _plugin_token_pattern(source_namespace: str, package_heads=None):
  heads = set(FRAMEWORK_SUBPACKAGES)
  heads.update(package_heads or ())
  subs = b'|'.join(re.escape(head.encode('ascii')) for head in sorted(heads))
  dotted = re.escape(source_namespace.encode('utf-8'))
  slash = re.escape(source_namespace.replace('.', '/').encode('utf-8'))
  under = re.escape(underscore_form(source_namespace).encode('utf-8'))
  return re.compile(
    rb'(?P<mixed>' + dotted + rb'/(?:' + subs + rb')(?=[/;]))'
    rb'|(?P<slash>' + slash + rb'/(?:' + subs + rb')(?=[/;]))'
    rb'|(?P<under>' + under + rb'_(?:' + subs + rb')(?=[_]))'
    rb'|(?P<dotted>' + dotted + rb'\.(?:' + subs + rb')\b)')


def _class_def_descriptors(image: _DexImage) -> frozenset:
  return frozenset(image.type_descriptor(class_def[0]) for class_def in image.class_defs)


def _own_string_forms(descriptors) -> tuple:
  """保守模式（带 .so 的插件）要原样保留的字符串：描述符 + 点号类名 + JNI 前缀。

  只保留描述符不够：插件常把 `Foo.class.getName()` 的结果和字面量比较，或把
  `Java_<mangled>_<method>` 静态导出给 so 用；这些形态不改才与"类名保持原名"一致。
  """
  strings = set(descriptors)
  jni_prefixes = []
  for descriptor in descriptors:
    text = descriptor.decode('utf-8', 'replace')
    if not (text.startswith('L') and text.endswith(';')):
      continue
    body = text[1:-1]
    strings.add(body.replace('/', '.').encode('utf-8'))
    mangled = body.replace('_', '_1').replace('/', '_')
    jni_prefixes.append(b'Java_' + mangled.encode('utf-8'))
  return frozenset(strings), tuple(jni_prefixes)


_OPCODE_UNITS = tuple(_FORMAT_UNITS[fmt] for fmt in OPCODE_FORMAT)


def _jni_mangle(slash_name: bytes) -> bytes:
  """JNI 名字压缩：`_` -> `_1`，其它非字母数字 -> `_0xxxx`，`/` -> `_`。"""
  out = bytearray()
  for value in slash_name:
    if value == 0x5f:  # '_'
      out += b'_1'
    elif value == 0x2f:  # '/'
      out += b'_'
    elif (0x30 <= value <= 0x39) or (0x41 <= value <= 0x5a) or (0x61 <= value <= 0x7a):
      out.append(value)
    else:
      out += b'_0' + format(value, '04x').encode('ascii')
  return bytes(out)


def _jni_class_prefix(slash_name: bytes) -> bytes:
  """`Java_<mangled class>_`（末尾带 '_'，避免 Foo/FooBar 前缀误配）。"""
  return b'Java_' + _jni_mangle(slash_name) + b'_'


class _ClassRenamePlan:
  """一次改写里的"类简单名映射"（与包前缀替换分开做）。

  映射 = `class_map` 的确定性函数，只依赖 (namespace, canonical 类名)：
  * framework kind：dex 里所有 class_def 都是框架类，source 侧形态直接来自
    class_def（source == canonical 时就是 canonical 相对路径）；
  * plugin kind：class_def 都是插件自己的类（own classes），框架类只以引用形态
    出现；own 类按入口包（`own_packages`）筛，第三方库包保持不动。

  source 已经是映射后的命名空间时，用 `class_map.FRAMEWORK_CLASSES` 反推
  canonical 相对路径；反推不到的框架类会在 `missing` 里记下来，framework kind
  直接 fail-closed（避免"只换了包前缀、简单名没换"的半改名载荷）。
  """

  def __init__(self, source_namespace, target_namespace, *, kind, framework_relative,
               own_descriptors, rename_own_classes, own_packages):
    self.source_namespace = source_namespace
    self.target_namespace = target_namespace
    self.kind = kind
    self.source_is_canonical = class_map.is_canonical(source_namespace)
    self.target_is_canonical = class_map.is_canonical(target_namespace)
    self.rename_own_classes = rename_own_classes
    self.own_packages = tuple(p for p in (own_packages or ()) if p)
    self.source_slash = source_namespace.replace('.', '/').encode()
    self.source_dotted = source_namespace.encode()
    self.source_under = underscore_form(source_namespace).encode()
    self.target_slash = target_namespace.replace('.', '/').encode()
    self.target_dotted = target_namespace.encode()
    self.target_under = underscore_form(target_namespace).encode()

    # canonical 相对路径集合：内置清单 + 调用方给的 framework_relative + 生成类
    # （R/BuildConfig 的 basename 固定，但所在包要随包段映射）。
    self.canonical_relative = set(framework_relative or ())
    self.canonical_relative |= set(class_map.framework_classes())
    for package in class_map.framework_packages():
      for generated in ('R', 'BuildConfig'):
        self.canonical_relative.add(package + '/' + generated)

    # source 形态 -> canonical 相对路径
    self.source_to_canonical = {}
    # canonical 相对路径 -> target 形态
    self.forward = {}
    for rel in self.canonical_relative:
      self._add_canonical_relative(rel)
    self.missing = set()

    # 插件自己的类（任意包）：整串描述符/点号名 -> 映射后的形态
    self.own_exact = {}
    # own 类描述符的 body（`com/vsim/alb/Operator$Profile`）-> 映射后的 body。
    # 供 `rewrite()` 处理**嵌入形态**（数组 `[L...;`、泛型 `...<L...;>;`）：这些
    # 不是整串，`own_exact` 匹配不到，必须按描述符扫（2026-11-18 vsim 插件现场：
    # 元素类改名成功、`[Lcom/vsim/alb/Operator$Profile;` 留在 canonical ⇒
    # `NoClassDefFoundError: Failed resolution of: [L...;`）。
    self.own_desc_map = {}
    self.jni_pairs_extra = []
    if kind == 'framework':
      # class_def 是权威的"本 dex 定义了哪些框架类"：清单没跟上的新类也从这里补
      for descriptor in own_descriptors or ():
        text = descriptor.decode('utf-8', 'replace')
        if not (text.startswith('L') and text.endswith(';')):
          continue
        body = text[1:-1]
        if body.startswith(self.source_slash.decode() + '/'):
          self._add_source_relative(body[len(self.source_slash) + 1:])
      if self.missing:
        raise DexNamespaceError(
          'cannot invert class names of source namespace '
          f'{self.source_namespace!r} (classes not in framework list: '
          f'{sorted(self.missing)[:5]}); rewrite from canonical or pass the canonical class list')
    elif kind == 'plugin' and rename_own_classes and self.source_is_canonical:
      # 插件 own 类只在 source 是 canonical 时能安全反推作者身份；source 已是映射
      # 后就 fail-closed（要求从源码重建），避免二次映射包段/类名。
      for descriptor in own_descriptors or ():
        text = descriptor.decode('utf-8', 'replace')
        if not (text.startswith('L') and text.endswith(';')):
          continue
        body = text[1:-1]
        if body.startswith(self.source_slash.decode() + '/'):
          # 在 source 命名空间下：按 framework 路径映射（canonical 身份 = 相对路径）
          self._add_own_source_relative(body[len(self.source_slash) + 1:])
        else:
          self._add_own_body(body)

    self.source_file = self._build_source_file_map()
    self.jni_pairs = self._build_jni_pairs()
    self.package_rules = self._build_package_rules(own_descriptors)

    # 精确描述符/点号名（own classes 用；framework 用正则处理嵌入形态）。
    # 字符类要含 '-'：d8 会生成 `Foo-IA` 这类接口访问器类（dex 描述符里合法）。
    # 终止符单独捕获：泛型签名里是 `Lpkg/Cls<TT;>;`（类名后是 `<` 不是 `;`），
    # 只认 `;` 会把参数化类型整串漏掉，包段被后面的包规则改掉、类名却留在
    # canonical（见 pitfall-class-name-map §9）。
    self._desc_re = re.compile(
      rb'L(' + re.escape(self.source_slash) + rb')/([A-Za-z0-9_$/-]+)([<;])')
    # own 类描述符的通用形态（只做 dict 查表，未命中原样返回）：数组/泛型里
    # `[Lpkg/Cls;`、`Ljava/util/List<Lpkg/Cls;>;` 都靠它改写。
    self._own_desc_re = re.compile(rb'L([A-Za-z0-9_$/-]+)([<;])')
    self._dotted_re = re.compile(
      rb'(?<![A-Za-z0-9_$])' + re.escape(self.source_dotted)
      + rb'\.([A-Za-z0-9_$]+(?:-[A-Za-z0-9_$]*)?(?:\.[A-Za-z0-9_$]+(?:-[A-Za-z0-9_$]*)?)*)')
    self._mixed_re = re.compile(
      rb'(?<![A-Za-z0-9_$/])' + re.escape(self.source_dotted)
      + rb'/([A-Za-z0-9_$/-]+)')
    self._source_file_re = re.compile(rb'([A-Za-z0-9_$]+)\.(java|kt)')

  # --- 构建映射表 -------------------------------------------------------
  def _add_canonical_relative(self, rel):
    canonical = rel.lstrip('/')
    source_rel = canonical if self.source_is_canonical else class_map.map_relative(
      self.source_namespace, canonical)
    target_rel = canonical if self.target_is_canonical else class_map.map_relative(
      self.target_namespace, canonical)
    self.source_to_canonical[source_rel.encode()] = canonical.encode()
    self.forward[canonical.encode()] = target_rel.encode()

  def _add_source_relative(self, rel):
    """source 形态的相对路径 -> 登记（source==canonical 时就是 canonical 身份）。"""
    rel = rel.lstrip('/')
    if not rel:
      return
    if self.source_is_canonical:
      canonical = rel
    else:
      canonical = self.source_to_canonical.get(rel.encode())
      if canonical is None:
        self.missing.add(rel)
        return
      canonical = canonical.decode()
    target_rel = canonical if self.target_is_canonical else class_map.map_relative(
      self.target_namespace, canonical)
    self.source_to_canonical[rel.encode()] = canonical.encode()
    self.forward[canonical.encode()] = target_rel.encode()

  def _add_own_source_relative(self, rel):
    """插件自己定义、且在 source 命名空间下的类（入口包过滤）。

    这里的 `rel` 是**作者身份**（相对包路径）：source==canonical 时就是 canonical
    相对路径；source==target（rewrite_own_classes）时也按同一身份理解。因此映射
    始终是 `map_relative(target, rel)`，与两次独立构建的结果一致。
    """
    rel = rel.lstrip('/')
    if not rel:
      return
    if self.own_packages:
      package = self.source_namespace + '.' + (
        rel.rsplit('/', 1)[0].replace('/', '.') if '/' in rel else '')
      package = package.rstrip('.')
      if not any(package == prefix or package.startswith(prefix + '.')
                 for prefix in self.own_packages):
        return
    canonical = rel
    target_rel = canonical if self.target_is_canonical else class_map.map_relative(
      self.target_namespace, canonical)
    self.source_to_canonical[rel.encode()] = canonical.encode()
    self.forward[canonical.encode()] = target_rel.encode()

  def _add_own_body(self, body):
    dotted = body.replace('/', '.')
    package = dotted.rpartition('.')[0]
    if self.own_packages and not any(
        package == prefix or package.startswith(prefix + '.') for prefix in self.own_packages):
      return
    if self.target_is_canonical or not self.rename_own_classes:
      return
    mapped = class_map.map_fqcn(self.target_namespace, dotted)
    if mapped == dotted:
      return
    self.own_exact[b'L' + body.encode() + b';'] = b'L' + mapped.replace('.', '/').encode() + b';'
    self.own_exact[dotted.encode()] = mapped.encode()
    self.own_desc_map[body.encode()] = mapped.replace('.', '/').encode()
    self.jni_pairs_extra.append((
      _jni_class_prefix(body.encode()), _jni_class_prefix(mapped.replace('.', '/').encode())))

  def _build_source_file_map(self):
    """`Albatross.java` -> `<Mapped>.java`；同名歧义（两个包都叫 HookRecord）不映射。"""
    owners = {}
    for source_rel, canonical in self.source_to_canonical.items():
      source_simple = source_rel.decode().rsplit('/', 1)[-1].split('$', 1)[0]
      target_rel = self.forward.get(canonical, canonical).decode()
      target_simple = target_rel.rsplit('/', 1)[-1].split('$', 1)[0]
      for ext in ('java', 'kt'):
        key = (source_simple + '.' + ext).encode()
        owners.setdefault(key, set()).add((target_simple + '.' + ext).encode())
    return {key: next(iter(values)) for key, values in owners.items() if len(values) == 1}

  def _build_jni_pairs(self):
    pairs = []
    for source_rel, canonical in self.source_to_canonical.items():
      target_rel = self.forward.get(canonical)
      if target_rel is None or target_rel == source_rel:
        continue
      pairs.append((
        _jni_class_prefix(self.source_slash + b'/' + source_rel),
        _jni_class_prefix(self.target_slash + b'/' + target_rel)))
    pairs.extend(self.jni_pairs_extra)
    # 长前缀在前：`core/FooBar` 先于 `core/Foo`，避免短前缀吃掉长类名
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return pairs

  def _build_package_rules(self, own_descriptors):
    """source 包路径 -> target 包路径（framework + canonical 源插件 own 包）。

    只替换**包前缀**（类路径由前面的类规则处理）；保留 source namespace 前缀，
    交给 `_rewrite_string_payload` 的 namespace token 替换统一收尾。
    """
    pairs = {}

    def add(canonical_package):
      if self.source_is_canonical:
        source_pkg = canonical_package
      else:
        source_pkg = class_map.map_package(self.source_namespace, canonical_package)
      target_pkg = (canonical_package if self.target_is_canonical
                    else class_map.map_package(self.target_namespace, canonical_package))
      if source_pkg and source_pkg != target_pkg:
        pairs[source_pkg] = target_pkg

    for package in class_map.framework_packages():
      add(package)
    if self.kind == 'plugin' and self.source_is_canonical and self.rename_own_classes:
      source_prefix = self.source_slash.decode() + '/'
      own_packages = set()
      for descriptor in own_descriptors or ():
        text = descriptor.decode('utf-8', 'replace')
        if not (text.startswith('L') and text.endswith(';')):
          continue
        body = text[1:-1]
        if not body.startswith(source_prefix):
          continue
        relative = body[len(source_prefix):]
        if '/' in relative:
          own_packages.add(relative.rsplit('/', 1)[0])
      for package in own_packages:
        if package in class_map.framework_packages():
          continue
        add(package)
    if not pairs:
      self.package_heads = set()
      return None
    self.package_heads = set()
    for key, value in pairs.items():
      self.package_heads.add(key.split('/', 1)[0])
      self.package_heads.add(value.split('/', 1)[0])
    dotted = [(self.source_dotted + b'.' + key.replace('/', '.').encode(),
               self.source_dotted + b'.' + value.replace('/', '.').encode())
              for key, value in pairs.items()]
    slash = [(key.encode(), value.encode()) for key, value in pairs.items()]
    dotted.sort(key=lambda item: len(item[0]), reverse=True)
    slash.sort(key=lambda item: len(item[0]), reverse=True)
    dotted_map = dict(dotted)
    slash_map = dict(slash)
    package_dotted_re = re.compile(
      rb'(?<![A-Za-z0-9_$.])(?:' + b'|'.join(re.escape(k) for k, _ in dotted)
      + rb')(?![A-Za-z0-9_$])')
    descriptor_pkg_re = re.compile(
      rb'L(?:' + b'|'.join(re.escape(self.source_slash + b'/' + k) for k, _ in slash)
      + rb')(?=[/;])')
    slash_pkg_re = re.compile(
      rb'(?<![A-Za-z0-9_$/])(?:' + b'|'.join(re.escape(self.source_slash + b'/' + k)
                                             for k, _ in slash)
      + rb')(?=[/;])')
    return (package_dotted_re, dotted_map,
            descriptor_pkg_re, slash_pkg_re,
            {self.source_slash + b'/' + k: self.source_slash + b'/' + v
             for k, v in slash_map.items()})

  # --- 改写 -------------------------------------------------------------
  def _map_relative(self, source_rel: bytes):
    canonical = self.source_to_canonical.get(source_rel)
    if canonical is None:
      text = source_rel.decode('utf-8', 'replace')
      last = text.rsplit('/', 1)[-1]
      # 只对"像类名"的框架相对路径兜底：`app/agent` 这种纯包路径/包级字符串
      # （BuildConfig.APPLICATION_ID 常量）不是类，不能把最后一段当类名再 hash；
      # Java 类型名以大写开头（R/BuildConfig/嵌套类同样），包段是小写。
      if (self.source_is_canonical and last[:1].isupper()
          and class_map.is_framework_relative(text)):
        # 清单没跟上的新框架类（或 framework_relative 为空）：结构化规则兜底，
        # 不能只返回 None 让包规则把它改成"包变了、类名还是旧名"的半映射。
        if self.target_is_canonical:
          return source_rel
        return class_map.map_relative(self.target_namespace, text).encode()
      return None
    return self.forward.get(canonical)

  def _rewrite_switch_map(self, payload: bytes):
    """`$SwitchMap$qing$albatross$core$Albatross$HookAction` -> 目标命名空间形态。

    javac 把 enum switch 的映射字段名按 `<FQCN with . and $ -> $>` 生成。它内嵌
    完整的 canonical 包名与类名，而 B 档只改描述符/点号名，改不到这里——实测
    一个 1414 类的 agent dex 里还剩 4 条这种字符串（`qing$albatross$...`）。
    字段名只被编译器生成的 switch 映射代码按 `field_id` 索引使用，改字符串不
    影响运行；反射读这个合成字段的代码不存在。

    返回 None = 不是我们要管的字符串（保持原样）。
    """
    prefix = b'$SwitchMap$'
    body = payload[len(prefix):]
    source_under = self.source_dotted.replace(b'.', b'$')
    if not body.startswith(source_under + b'$'):
      return None
    segments = body[len(source_under) + 1:].split(b'$')
    if not segments or not all(segments):
      return None
    # 还原相对路径：包段小写、类名大写（Java 命名约定 = 已有的映射表口径）。
    relative = bytearray(segments[0])
    for index in range(1, len(segments)):
      relative += b'$' if segments[index - 1][:1].isupper() else b'/'
      relative += segments[index]
    target_rel = self._map_relative(bytes(relative))
    if target_rel is None:
      return None
    return (prefix + self.target_dotted.replace(b'.', b'$') + b'$'
            + target_rel.replace(b'/', b'$'))

  def rewrite(self, payload: bytes) -> bytes:
    if not payload:
      return payload
    # 1) own classes 的整串形态（描述符/点号名）——严格整串匹配，避免误改正文
    exact = self.own_exact.get(payload)
    if exact is not None:
      payload = exact
    # 1.5) own 类描述符的**嵌入**形态：数组 `[Lpkg/Cls;`、泛型 `...<Lpkg/Cls;>;`。
    #      整串匹配（step 1）覆盖不到，而这些类型的元素类会被 step 3/包规则改名 ⇒
    #      数组名留在 canonical，运行到该类型时
    #      `NoClassDefFoundError: Failed resolution of: [Lpkg/Cls;`（2026-11-18
    #      真机现场出现过内部类/普通类数组两种形态）。按描述符扫，
    #      映射表只含 own 类，框架/第三方描述符原样返回。
    if self.own_desc_map:
      def sub_own_descriptor(match):
        mapped = self.own_desc_map.get(match.group(1))
        if mapped is None:
          return match.group(0)
        return b'L' + mapped + match.group(2)

      payload = self._own_desc_re.sub(sub_own_descriptor, payload)
    # 2) 精确 source_file（`Albatross.java`）
    m = self._source_file_re.fullmatch(payload)
    if m is not None:
      mapped = self.source_file.get(payload)
      if mapped is not None:
        return mapped
    # 2.5) javac 给 enum switch 生成的合成字段名：
    #      `$SwitchMap$<pkg>$<Class>[$<nested>]`（点号与嵌套分隔符都被换成 `$`）。
    #      它不是描述符/点号名，前面几条正则都匹配不到，但字符串里内嵌了
    #      canonical 包名/类名——B 档（按次注入命名空间）下最直白的类名残留。
    #      这类字段只被编译器生成的 switch 映射代码按索引使用，改名不影响运行。
    if payload.startswith(b'$SwitchMap$'):
      rewritten = self._rewrite_switch_map(payload)
      if rewritten is not None:
        return rewritten
    # 3) 嵌入/整串描述符（含泛型签名里的 L...; / L...< 与 [L...;）
    def sub_descriptor(match):
      rel = match.group(2)
      terminator = match.group(3)
      target_rel = self._map_relative(rel)
      if target_rel is None:
        return match.group(0)
      return b'L' + self.source_slash + b'/' + target_rel + terminator

    payload = self._desc_re.sub(sub_descriptor, payload)
    # 4) 点号形态（整串或文本里的 FQCN）
    def sub_dotted(match):
      rel = match.group(1).replace(b'.', b'/')
      target_rel = self._map_relative(rel)
      if target_rel is None:
        return match.group(0)
      return self.source_dotted + b'.' + target_rel.replace(b'/', b'.')

    payload = self._dotted_re.sub(sub_dotted, payload)
    # 5) 混合形态 `qing.albatross/core/Foo`
    def sub_mixed(match):
      target_rel = self._map_relative(match.group(1))
      if target_rel is None:
        return match.group(0)
      return self.source_dotted + b'/' + target_rel

    payload = self._mixed_re.sub(sub_mixed, payload)
    # 6) 包前缀（未在类清单里的类/包级字符串：wildcard import、@TargetClass 包名等）
    if self.package_rules is not None:
      package_dotted_re, dotted_map, descriptor_pkg_re, slash_pkg_re, slash_map = (
        self.package_rules)
      payload = package_dotted_re.sub(lambda match: dotted_map[match.group(0)], payload)
      payload = descriptor_pkg_re.sub(
        lambda match: b'L' + slash_map[match.group(0)[1:]], payload)
      payload = slash_pkg_re.sub(lambda match: slash_map[match.group(0)], payload)
    # 7) JNI 静态导出名（只有 Java_ 开头的字符串才需要扫）
    if payload.startswith(b'Java_'):
      for source_prefix, target_prefix in self.jni_pairs:
        payload = payload.replace(source_prefix, target_prefix)
    return payload


def _rewrite_string_payload(payload: bytes, source_namespace: str, target_namespace: str,
                            pattern, plan, own_strings=(), own_jni_prefixes=()) -> bytes:
  """单遍改写：先映射类简单名，再做包前缀 token 替换。

  own_strings / own_jni_prefixes 只在保守模式（带 .so 的插件）非空：插件自己的
  类名保持原样，`Java_<pkg>_<cls>_<method>` 静态导出因此不会失配。
  """
  if own_strings and payload in own_strings:
    return payload
  for prefix in own_jni_prefixes:
    if payload.startswith(prefix):
      return payload
  payload = plan.rewrite(payload)
  source_dotted = source_namespace.encode('utf-8')
  source_slash = source_namespace.replace('.', '/').encode('utf-8')
  target_dotted = target_namespace.encode('utf-8')
  target_slash = target_namespace.replace('.', '/').encode('utf-8')
  target_under = underscore_form(target_namespace).encode('utf-8')
  source_under = underscore_form(source_namespace).encode('utf-8')

  if pattern is None:
    return payload

  def substitute(match):
    group = match.lastgroup
    matched = match.group(0)
    if group == 'mixed':
      # qing.albatross/core/Foo -> <ns>/core/Foo
      return target_slash + matched[len(source_dotted):]
    if group == 'slash':
      return target_slash + matched[len(source_slash):]
    if group == 'under':
      return target_under + matched[len(source_under):]
    return target_dotted + matched[len(source_dotted):]

  return pattern.sub(substitute, payload)


# ---------------------------------------------------------------------------
# 重建器
# ---------------------------------------------------------------------------
class _Rewriter:
  def __init__(self, image: _DexImage, source_namespace: str, target_namespace: str, *,
               kind: str, framework_relative=None, own_descriptors=None,
               rename_own_classes: bool = True, own_packages=None,
               native_plan: NativeMethodPlan | None = None):
    self.image = image
    self.source_namespace = source_namespace
    self.target_namespace = target_namespace
    self.kind = kind
    self.framework_relative = frozenset(framework_relative or ())
    self.own_descriptors = frozenset(own_descriptors or ())
    self.native_plan = native_plan or NativeMethodPlan.empty()
    # 保守模式（带 .so 的插件）只改框架引用，own 类的描述符/点号名/JNI 前缀
    # 整串保留（否则 `Java_<pkg>_<cls>_<method>` 静态导出会失配）。
    if rename_own_classes:
      self.own_strings, self.own_jni_prefixes = frozenset(), ()
    else:
      self.own_strings, self.own_jni_prefixes = _own_string_forms(self.own_descriptors)
    self.plan = _ClassRenamePlan(
      source_namespace, target_namespace, kind=kind,
      framework_relative=self.framework_relative,
      own_descriptors=self.own_descriptors,
      rename_own_classes=rename_own_classes, own_packages=own_packages)
    self.pattern = (_framework_token_pattern(source_namespace) if kind == 'framework'
                    else _plugin_token_pattern(source_namespace, self.plan.package_heads))
    self.offsets = {}
    self.sections = {}
    self.data_off = 0
    self.table_offsets = {}
    self.method_renames = {}

  # --- 阶段 0：P4 方法名选择 ---------------------------------------------
  def _compute_method_renames(self):
    """按 (canonical 声明类, 名字, proto) 选需要改名的 method_id。

    只匹配 declarations：同名普通方法、插件 own 类的方法、非框架同名 native 都
    不会被误伤。映射值只依赖名字（与源码层 P4 的 method_map 同源）。
    """
    plan = self.native_plan
    self.method_renames = {}
    if not plan:
      return
    decl = plan.declarations
    decl_classes = {cls for cls, _name, _proto in decl}
    decl_names = {name for _cls, name, _proto in decl}
    class_cache = {}
    proto_cache = {}
    for old_idx, (class_idx, proto_idx, name_idx) in enumerate(self.image.methods):
      name = self.image.string(name_idx).decode('utf-8', 'replace')
      if name not in decl_names:
        continue
      canonical_desc = class_cache.get(class_idx)
      if canonical_desc is None:
        canonical_desc = _canonical_class_descriptor(
          self.image.type_descriptor(class_idx), self.plan)
        class_cache[class_idx] = canonical_desc
      if canonical_desc not in decl_classes:
        continue
      proto = proto_cache.get(proto_idx)
      if proto is None:
        proto = _proto_descriptor(self.image, proto_idx, self.plan)
        proto_cache[proto_idx] = proto
      if (canonical_desc, name, proto) not in decl:
        continue
      mapped = plan.methods.get(name)
      if mapped:
        self.method_renames[old_idx] = mapped

  # --- 阶段 1：字符串 ---------------------------------------------------
  def _build_strings(self):
    old = self.image.strings
    old_count = len(old)
    rewritten = [
      _rewrite_string_payload(p, self.source_namespace, self.target_namespace, self.pattern,
                              self.plan, self.own_strings, self.own_jni_prefixes)
      for p in old
    ]
    if len(set(rewritten)) != len(rewritten):
      raise DexNamespaceError(
        'namespace rewrite maps two different strings onto the same value; '
        f'namespace {self.target_namespace!r} collides with the dex string table')
    # P4：mapped 方法名作为**新字符串**加入输出池。不能就地改旧字符串——同一个
    # string_idx 可能被别的普通方法/反射字面量共用（改名会误伤那些引用）。
    needed = sorted(set(self.method_renames.values()))
    extras = [name.encode('utf-8') for name in needed
              if name.encode('utf-8') not in set(rewritten)]
    extras = list(dict.fromkeys(extras))  # 去重且保持顺序
    self.new_payloads = rewritten + extras
    if len(self.new_payloads) > 0x10000:
      raise DexNamespaceError(
        f'P4 rewrite would grow string_ids to {len(self.new_payloads)} (> 65535); '
        'jumbo string upgrade is not supported')
    keys = [mutf8_code_units(p) for p in self.new_payloads]
    self.string_keys = keys  # 按输出池索引存
    order = sorted(range(len(self.new_payloads)), key=lambda i: keys[i])
    for i in range(1, len(order)):
      if keys[order[i - 1]] >= keys[order[i]]:
        raise DexNamespaceError('internal: rewritten string table is not strictly sorted')
    self.string_order = order
    self.string_map = [0] * old_count
    position = {payload_idx: new_idx for new_idx, payload_idx in enumerate(order)}
    for old_idx in range(old_count):
      self.string_map[old_idx] = position[old_idx]
    # 输出池里每个 mapped 名的最终 string_idx（mapped 名是纯 ASCII；不要 decode
    # 全部 payload —— dex 的 MUTF-8 不保证是合法 UTF-8）。
    needed_payloads = {name.encode('utf-8'): name for name in needed}
    payload_index = {}
    for idx, payload in enumerate(self.new_payloads):
      if payload in needed_payloads:
        payload_index[payload] = idx
    self.name_to_index = {}
    for name in needed:
      payload = name.encode('utf-8')
      idx = payload_index.get(payload)
      if idx is None:
        raise DexNamespaceError(f'internal: mapped native method name {name!r} missing '
                                'from the rewritten string table')
      self.name_to_index[name] = position[idx]
    self.ordered_string_keys = [keys[payload_idx] for payload_idx in order]
    self.old_string_count = old_count

  # --- 阶段 2：索引表 ---------------------------------------------------
  def _build_tables(self):
    image = self.image

    self.type_map = [0] * image.type_ids_size
    type_entries = []
    for old_idx in range(image.type_ids_size):
      descriptor_idx = struct.unpack_from('<I', image.data, image.type_ids_off + old_idx * 4)[0]
      if descriptor_idx >= image.string_ids_size:
        raise DexNamespaceError(f'type_id {old_idx} descriptor index out of range')
      type_entries.append((self.string_map[descriptor_idx], old_idx))
    type_entries.sort()
    for i in range(1, len(type_entries)):
      if type_entries[i - 1][0] >= type_entries[i][0]:
        raise DexNamespaceError('internal: rewritten type_ids are not strictly sorted')
    self.type_order = [entry[1] for entry in type_entries]
    for new_idx, entry in enumerate(type_entries):
      self.type_map[entry[1]] = new_idx

    # proto：先 return type，再参数表字典序（含"前缀更短在前"）
    proto_entries = []
    for old_idx, (_shorty, return_idx, params_off) in enumerate(image.protos):
      params = image.read_type_list(params_off) if params_off else []
      proto_entries.append((self.type_map[return_idx], tuple(self.type_map[t] for t in params), old_idx))
    proto_entries.sort(key=lambda e: (e[0], e[1]))
    for i in range(1, len(proto_entries)):
      if proto_entries[i - 1][:2] == proto_entries[i][:2]:
        raise DexNamespaceError('internal: duplicate proto_id after rewrite')
    self.proto_order = [entry[2] for entry in proto_entries]
    self.proto_map = [0] * image.proto_ids_size
    for new_idx, old_idx in enumerate(self.proto_order):
      self.proto_map[old_idx] = new_idx

    field_entries = []
    for old_idx, (class_idx, type_idx, name_idx) in enumerate(image.fields):
      field_entries.append((self.type_map[class_idx], self.string_map[name_idx],
                            self.type_map[type_idx], old_idx))
    field_entries.sort()
    for i in range(1, len(field_entries)):
      if field_entries[i - 1][:3] == field_entries[i][:3]:
        raise DexNamespaceError('internal: duplicate field_id after rewrite')
    self._field_entries = field_entries
    self.field_order = [entry[3] for entry in field_entries]
    self.field_map = [0] * image.field_ids_size
    for new_idx, entry in enumerate(field_entries):
      self.field_map[entry[3]] = new_idx

    method_entries = []
    for old_idx, (class_idx, proto_idx, name_idx) in enumerate(image.methods):
      mapped_name = self.method_renames.get(old_idx)
      if mapped_name is not None:
        name_string = self.name_to_index[mapped_name]
      else:
        name_string = self.string_map[name_idx]
      method_entries.append((self.type_map[class_idx], name_string,
                             self.proto_map[proto_idx], old_idx))
    method_entries.sort(key=lambda e: (e[0], e[1], e[2]))
    for i in range(1, len(method_entries)):
      if method_entries[i - 1][:3] == method_entries[i][:3]:
        raise DexNamespaceError('internal: duplicate method_id after rewrite')
    self._method_entries = method_entries
    self.method_order = [entry[3] for entry in method_entries]
    self.method_map = [0] * image.method_ids_size
    for new_idx, entry in enumerate(method_entries):
      self.method_map[entry[3]] = new_idx

    # class_defs 不能按 class_idx 排序：dex >= 037 的 verifier 要求"父类/接口必须先
    # 出现"（art/libdexfile/dex/dex_file_verifier.cc:2744-2790，
    # kClassDefinitionOrderEnforcedVersion=37）。d8 的原始顺序已满足该约束，所以
    # 原样保留顺序、只重映射 class_idx。
    class_entries = [(self.type_map[cd[0]], i) for i, cd in enumerate(image.class_defs)]
    if len({entry[0] for entry in class_entries}) != len(class_entries):
      raise DexNamespaceError('internal: duplicate class_def after rewrite')
    self._class_entries = class_entries

    self.call_site_map = list(range(image.call_sites_size))
    self.method_handle_map = list(range(image.method_handles_size))
    self._check_u16_limits()

  def _check_u16_limits(self):
    """class_idx/superclass_idx 与 16 位指令索引都必须装得下。"""
    image = self.image
    limit = 0x10000
    for name, size in (('type_ids_size', image.type_ids_size),
                       ('proto_ids_size', image.proto_ids_size),
                       ('field_ids_size', image.field_ids_size),
                       ('method_ids_size', image.method_ids_size),
                       ('string_ids_size', image.string_ids_size)):
      if size > limit:
        raise DexNamespaceError(
          f'{name} {size} exceeds the uint16 index limit; this rebuild only patches index '
          'fields in place (no const-string/jumbo or code re-layout)')
    output_strings = getattr(self, 'new_payloads', None)
    if output_strings is not None and len(output_strings) > limit:
      raise DexNamespaceError(
        f'rewritten string_ids {len(output_strings)} exceeds the uint16 index limit; '
        'this rebuild only patches index fields in place (no const-string/jumbo)')

  # --- 阶段 3：收集数据项（必须先于发射全部发现，保证段内连续） ----------
  def _collect_items(self):
    image = self.image
    self.type_lists = set()
    self.annotation_items = set()
    self.annotation_sets = set()
    self.annotation_set_ref_lists = set()
    self.annotations_dirs = set()
    self.debug_infos = set()
    self.code_items = set()
    self.class_datas = set()
    self.encoded_arrays = set()

    for _shorty, _return, params_off in image.protos:
      if params_off:
        self.type_lists.add(params_off)
    for class_def in image.class_defs:
      _class_idx, _access, _super, interfaces_off, _source, annotations_off, \
        class_data_off, static_values_off = class_def
      if interfaces_off:
        self.type_lists.add(interfaces_off)
      if annotations_off:
        self.annotations_dirs.add(annotations_off)
      if class_data_off:
        self.class_datas.add(class_data_off)
      if static_values_off:
        self.encoded_arrays.add(static_values_off)
    for class_data_off in self.class_datas:
      data = image.read_class_data(class_data_off)
      for group in ('direct_methods', 'virtual_methods'):
        for _idx, _access, code_off in data[group]:
          if code_off:
            self.code_items.add(code_off)
    for code_off in self.code_items:
      code = image.read_code_item(code_off)
      if code['debug_info_off']:
        self.debug_infos.add(code['debug_info_off'])
    for dir_off in self.annotations_dirs:
      class_ann, fields, methods, params = image.read_annotations_directory(dir_off)
      if class_ann:
        self.annotation_sets.add(class_ann)
      for _field_idx, ann_off in fields:
        if ann_off:
          self.annotation_sets.add(ann_off)
      for _method_idx, ann_off in methods:
        if ann_off:
          self.annotation_sets.add(ann_off)
      for _method_idx, ref_off in params:
        if ref_off:
          self.annotation_set_ref_lists.add(ref_off)
    for ref_off in self.annotation_set_ref_lists:
      for set_off in image.read_annotation_set_ref_list(ref_off):
        if set_off:
          self.annotation_sets.add(set_off)
    for set_off in self.annotation_sets:
      for item_off in image.read_annotation_set(set_off):
        if item_off:
          self.annotation_items.add(item_off)
    for i in range(image.call_sites_size):
      off = image.call_site_offset(i)
      if off:
        self.encoded_arrays.add(off)

  # --- 阶段 4：布局与发射 ----------------------------------------------
  def build(self) -> bytes:
    self._compute_method_renames()
    self._build_strings()
    self._build_tables()
    self._collect_items()
    self._layout()
    self._emit_data()
    return self._assemble()

  def _layout(self):
    image = self.image
    sizes = (
      ('string_ids', 4 * len(self.new_payloads)),
      ('type_ids', 4 * image.type_ids_size),
      ('proto_ids', 12 * image.proto_ids_size),
      ('field_ids', 8 * image.field_ids_size),
      ('method_ids', 8 * image.method_ids_size),
      ('class_defs', 32 * image.class_defs_size),
      ('call_site_ids', 4 * image.call_sites_size),
      ('method_handles', 8 * image.method_handles_size),
    )
    offset = HEADER_SIZE
    self.table_offsets = {}
    for name, size in sizes:
      self.table_offsets[name] = offset if size else 0
      offset += size
    self.data_off = (offset + 3) & ~3
    self.data = _Sink()

  def _data_offset(self) -> int:
    return self.data_off + len(self.data)

  def _memo(self, kind: int, old_off: int):
    return self.offsets.get((kind, old_off))

  def _begin(self, kind: int, old_off: int) -> int:
    existing = self._memo(kind, old_off)
    if existing is not None:
      raise DexNamespaceError(f'internal: item 0x{kind:04x} at {old_off} emitted twice')
    self.data.align(ALIGNMENT[kind])
    new_off = self._data_offset()
    self.offsets[(kind, old_off)] = new_off
    self.sections.setdefault(kind, []).append(new_off)
    return new_off

  def _finish(self, kind: int, new_off: int, sink: _Sink, expected_len=None):
    self.data.raw(bytes(sink.buf))
    expected = len(sink) if expected_len is None else expected_len
    if self._data_offset() != new_off + expected:
      raise DexNamespaceError(f'internal: 0x{kind:04x} item offset drift')

  def _emit_data(self):
    image = self.image
    self.string_offsets_new = [0] * len(self.new_payloads)
    for new_idx, payload_idx in enumerate(self.string_order):
      new_off = self._data_offset()
      sink = _Sink()
      # UTF-16 code unit 数就是排序键长度，不必再解一遍 MUTF-8
      sink.uleb(len(self.string_keys[payload_idx]))
      sink.raw(self.new_payloads[payload_idx])
      sink.u8(0)
      if payload_idx < self.old_string_count:
        self.offsets[(K_STRING_DATA_ITEM, image.string_offsets[payload_idx])] = new_off
      self.sections.setdefault(K_STRING_DATA_ITEM, []).append(new_off)
      self._finish(K_STRING_DATA_ITEM, new_off, sink)
      self.string_offsets_new[new_idx] = new_off

    for old_off in sorted(self.type_lists):
      self._emit_type_list(old_off)
    for old_off in sorted(self.annotation_items):
      self._emit_annotation_item(old_off)
    for old_off in sorted(self.annotation_sets):
      self._emit_annotation_set(old_off)
    for old_off in sorted(self.annotation_set_ref_lists):
      self._emit_annotation_set_ref_list(old_off)
    for old_off in sorted(self.annotations_dirs):
      self._emit_annotations_directory(old_off)
    for old_off in sorted(self.debug_infos):
      self._emit_debug_info(old_off)
    for old_off in sorted(self.code_items):
      self._emit_code_item(old_off)
    for old_off in sorted(self.class_datas):
      self._emit_class_data(old_off)
    for old_off in sorted(self.encoded_arrays):
      self._emit_encoded_array_item(old_off)

  def _emit_type_list(self, old_off):
    if self._memo(K_TYPE_LIST, old_off) is not None:
      return
    new_off = self._begin(K_TYPE_LIST, old_off)
    types = self.image.read_type_list(old_off)
    sink = _Sink()
    sink.u32(len(types))
    for type_idx in types:
      sink.u16(self.type_map[type_idx])
    self._finish(K_TYPE_LIST, new_off, sink)

  def _emit_annotation_item(self, old_off):
    if self._memo(K_ANNOTATION_ITEM, old_off) is not None:
      return
    new_off = self._begin(K_ANNOTATION_ITEM, old_off)
    image = self.image
    visibility, _type_idx, _pos = image.read_annotation_item(old_off)
    sink = _Sink()
    sink.u8(visibility)
    self._encode_annotation(sink, old_off + 1)
    self._finish(K_ANNOTATION_ITEM, new_off, sink)

  def _annotation_type_idx(self, old_off) -> int:
    _visibility, type_idx, _pos = self.image.read_annotation_item(old_off)
    return self.type_map[type_idx]

  def _emit_annotation_set(self, old_off):
    if self._memo(K_ANNOTATION_SET_ITEM, old_off) is not None:
      return
    image = self.image
    entries = [off for off in image.read_annotation_set(old_off) if off]
    for item_off in sorted(entries):
      self._emit_annotation_item(item_off)
    # verifier：annotation_set 条目按 annotation 的 type_idx 严格递增
    entries.sort(key=self._annotation_type_idx)
    new_off = self._begin(K_ANNOTATION_SET_ITEM, old_off)
    sink = _Sink()
    sink.u32(len(entries))
    for item_off in entries:
      sink.u32(self._memo(K_ANNOTATION_ITEM, item_off))
    self._finish(K_ANNOTATION_SET_ITEM, new_off, sink)

  def _emit_annotation_set_ref_list(self, old_off):
    if self._memo(K_ANNOTATION_SET_REF_LIST, old_off) is not None:
      return
    image = self.image
    # 位置有意义：第 i 项对应第 i 个参数的注解集，0 = 该参数没有注解。绝不能
    # 过滤 0（否则后续参数的注解整体前移，语义就变了）。
    entries = image.read_annotation_set_ref_list(old_off)
    for set_off in sorted(off for off in entries if off):
      self._emit_annotation_set(set_off)
    new_off = self._begin(K_ANNOTATION_SET_REF_LIST, old_off)
    sink = _Sink()
    sink.u32(len(entries))
    for set_off in entries:
      sink.u32(self._memo(K_ANNOTATION_SET_ITEM, set_off) if set_off else 0)
    self._finish(K_ANNOTATION_SET_REF_LIST, new_off, sink)

  def _emit_annotations_directory(self, old_off):
    if self._memo(K_ANNOTATIONS_DIRECTORY_ITEM, old_off) is not None:
      return
    image = self.image
    class_ann, fields, methods, params = image.read_annotations_directory(old_off)
    if class_ann:
      self._emit_annotation_set(class_ann)
    for _idx, ann_off in fields:
      if ann_off:
        self._emit_annotation_set(ann_off)
    for _idx, ann_off in methods:
      if ann_off:
        self._emit_annotation_set(ann_off)
    for _idx, ann_off in params:
      if ann_off:
        self._emit_annotation_set_ref_list(ann_off)
    # verifier：field/method 条目按 idx 严格递增
    fields = sorted(((self.field_map[idx], off) for idx, off in fields), key=lambda e: e[0])
    methods = sorted(((self.method_map[idx], off) for idx, off in methods), key=lambda e: e[0])
    params = sorted(((self.method_map[idx], off) for idx, off in params), key=lambda e: e[0])
    new_off = self._begin(K_ANNOTATIONS_DIRECTORY_ITEM, old_off)
    sink = _Sink()
    sink.u32(self._memo(K_ANNOTATION_SET_ITEM, class_ann) if class_ann else 0)
    sink.u32(len(fields))
    sink.u32(len(methods))
    sink.u32(len(params))
    for idx, ann_off in fields:
      sink.u32(idx)
      sink.u32(self._memo(K_ANNOTATION_SET_ITEM, ann_off) if ann_off else 0)
    for idx, ann_off in methods:
      sink.u32(idx)
      sink.u32(self._memo(K_ANNOTATION_SET_ITEM, ann_off) if ann_off else 0)
    for idx, ann_off in params:
      sink.u32(idx)
      sink.u32(self._memo(K_ANNOTATION_SET_REF_LIST, ann_off) if ann_off else 0)
    self._finish(K_ANNOTATIONS_DIRECTORY_ITEM, new_off, sink)

  def _emit_debug_info(self, old_off):
    if self._memo(K_DEBUG_INFO_ITEM, old_off) is not None:
      return
    new_off = self._begin(K_DEBUG_INFO_ITEM, old_off)
    line_start, param_names, ops = self.image.read_debug_info(old_off)
    sink = _Sink()
    sink.uleb(line_start)
    sink.uleb(len(param_names))
    for value in param_names:
      sink.uleb(0 if value == 0 else self.string_map[value - 1] + 1)
    for op, arg in ops:
      if op == 0x00:
        sink.u8(0)
      elif op == 0x01:
        sink.u8(op)
        sink.uleb(arg)
      elif op == 0x02:
        sink.u8(op)
        sink.sleb(arg)
      elif op in (0x03, 0x04):
        reg, name, typ, sig = arg
        sink.u8(op)
        sink.uleb(reg)
        sink.uleb(0 if name == 0 else self.string_map[name - 1] + 1)
        sink.uleb(0 if typ == 0 else self.type_map[typ - 1] + 1)
        if op == 0x04:
          sink.uleb(0 if sig == 0 else self.string_map[sig - 1] + 1)
      elif op in (0x05, 0x06):
        sink.u8(op)
        sink.uleb(arg)
      elif op in (0x07, 0x08):
        sink.u8(op)
      elif op == 0x09:
        sink.u8(op)
        sink.uleb(0 if arg == 0 else self.string_map[arg - 1] + 1)
      else:
        sink.u8(op)
    self._finish(K_DEBUG_INFO_ITEM, new_off, sink)

  def _emit_code_item(self, old_off):
    if self._memo(K_CODE_ITEM, old_off) is not None:
      return
    new_off = self._begin(K_CODE_ITEM, old_off)
    image = self.image
    code = image.read_code_item(old_off)
    debug_off = 0
    if code['debug_info_off']:
      self._emit_debug_info(code['debug_info_off'])
      debug_off = self._memo(K_DEBUG_INFO_ITEM, code['debug_info_off'])
    insns = list(code['insns'])

    def patch(op, index, units):
      refs = INDEX_REFS.get(op)
      if not refs:
        return
      for unit_index, kind, width in refs:
        if width == 16:
          new = self._map_index(kind, units[index + unit_index])
          if new > 0xFFFF:
            raise DexNamespaceError(
              f'{kind} index {new} does not fit the uint16 instruction field; '
              'this dex is too large for an in-place namespace rebuild')
          units[index + unit_index] = new
        else:
          old = units[index + unit_index] | (units[index + unit_index + 1] << 16)
          new = self._map_index(kind, old)
          if new > 0xFFFFFFFF:
            raise DexNamespaceError(f'{kind} index {new} does not fit uint32')
          units[index + unit_index] = new & 0xFFFF
          units[index + unit_index + 1] = (new >> 16) & 0xFFFF

    _walk_insns(insns, patch)

    sink = _Sink()
    sink.u16(code['registers_size'])
    sink.u16(code['ins_size'])
    sink.u16(code['outs_size'])
    sink.u16(code['tries_size'])
    sink.u32(debug_off)
    sink.u32(code['insns_size'])
    for unit in insns:
      sink.u16(unit)
    handlers = code['handlers']
    if handlers and code['tries_size']:
      if code['insns_size'] % 2:
        sink.u16(0)
      handler_sink = _Sink()
      handler_sink.uleb(handlers['count'])
      handler_offsets = {}
      for old_rel, size, pairs, catch_all in handlers['handlers']:
        handler_offsets[old_rel] = len(handler_sink)
        handler_sink.sleb(size)
        for type_idx, address in pairs:
          handler_sink.uleb(self.type_map[type_idx])
          handler_sink.uleb(address)
        if size <= 0:
          handler_sink.uleb(catch_all if catch_all is not None else 0)
      for start_addr, insn_count, old_handler_off in handlers['tries']:
        if old_handler_off not in handler_offsets:
          raise DexNamespaceError(
            f'code_item at {old_off} references unknown catch handler {old_handler_off}')
        sink.u32(start_addr)
        sink.u16(insn_count)
        sink.u16(handler_offsets[old_handler_off])
      sink.raw(bytes(handler_sink.buf))
    self._finish(K_CODE_ITEM, new_off, sink)

  def _emit_class_data(self, old_off):
    if self._memo(K_CLASS_DATA_ITEM, old_off) is not None:
      return
    image = self.image
    data = image.read_class_data(old_off)
    for group in ('direct_methods', 'virtual_methods'):
      for _idx, _access, code_off in data[group]:
        if code_off:
          self._emit_code_item(code_off)
    new_off = self._begin(K_CLASS_DATA_ITEM, old_off)
    sink = _Sink()
    static_fields = sorted(((self.field_map[idx], access) for idx, access in data['static_fields']),
                           key=lambda e: e[0])
    instance_fields = sorted(((self.field_map[idx], access) for idx, access in data['instance_fields']),
                             key=lambda e: e[0])
    direct_methods = sorted(((self.method_map[idx], access, code)
                             for idx, access, code in data['direct_methods']), key=lambda e: e[0])
    virtual_methods = sorted(((self.method_map[idx], access, code)
                              for idx, access, code in data['virtual_methods']), key=lambda e: e[0])
    sink.uleb(len(static_fields))
    sink.uleb(len(instance_fields))
    sink.uleb(len(direct_methods))
    sink.uleb(len(virtual_methods))
    for group in (static_fields, instance_fields):
      previous = 0
      for index, access in group:
        sink.uleb(index - previous)
        sink.uleb(access)
        previous = index
    for group in (direct_methods, virtual_methods):
      previous = 0
      for index, access, code_off in group:
        sink.uleb(index - previous)
        sink.uleb(access)
        sink.uleb(self._memo(K_CODE_ITEM, code_off) if code_off else 0)
        previous = index
    self._finish(K_CLASS_DATA_ITEM, new_off, sink)

  def _emit_encoded_array_item(self, old_off):
    if self._memo(K_ENCODED_ARRAY_ITEM, old_off) is not None:
      return
    image = self.image
    new_off = self._begin(K_ENCODED_ARRAY_ITEM, old_off)
    sink = _Sink()
    size, pos = read_uleb(image.data, old_off)
    sink.uleb(size)
    for _ in range(size):
      pos = self._encode_value(sink, pos)
    self._finish(K_ENCODED_ARRAY_ITEM, new_off, sink)

  # --- 编码辅助 ---------------------------------------------------------
  def _map_index(self, kind, index):
    if kind == _STRING:
      return self.string_map[index]
    if kind == _TYPE:
      return self.type_map[index]
    if kind == _FIELD:
      return self.field_map[index]
    if kind == _METHOD:
      return self.method_map[index]
    if kind == _PROTO:
      return self.proto_map[index]
    if kind == _CALL_SITE:
      return self.call_site_map[index]
    if kind == _METHOD_HANDLE:
      return self.method_handle_map[index]
    raise DexNamespaceError(f'unknown index kind {kind!r}')

  def _encode_value(self, sink: _Sink, pos: int) -> int:
    data = self.image.data
    header = data[pos]
    pos += 1
    value_type = header & 0x1F
    value_arg = header >> 5
    if value_type == VALUE_ARRAY:
      size, pos = read_uleb(data, pos)
      sink.u8(header)
      sink.uleb(size)
      for _ in range(size):
        pos = self._encode_value(sink, pos)
      return pos
    if value_type == VALUE_ANNOTATION:
      sink.u8(header)
      return self._encode_annotation(sink, pos)
    if value_type in (VALUE_NULL, VALUE_BOOLEAN):
      sink.u8(header)
      return pos
    width = value_arg + 1
    raw = data[pos:pos + width]
    if len(raw) != width:
      raise DexNamespaceError(f'truncated encoded_value at {pos}')
    pos += width
    kind = VALUE_INDEX_KIND.get(value_type)
    if kind is None:
      sink.u8(header)
      sink.raw(raw)
      return pos
    value = int.from_bytes(raw, 'little')
    new_value = self._map_index(kind, value)
    # 索引类 encoded_value 的宽度由"值需要几个字节"决定：重排后索引可能跨过
    # 0x100/0x10000 边界，必须按新值重算 value_arg（否则 ART 读到截断值）。
    width = max(1, (new_value.bit_length() + 7) // 8)
    if width > 8:
      raise DexNamespaceError(f'encoded_value index {new_value} needs {width} bytes')
    sink.u8(((width - 1) << 5) | value_type)
    sink.raw(new_value.to_bytes(width, 'little'))
    return pos

  def _encode_annotation(self, sink: _Sink, pos: int) -> int:
    """encoded_annotation：type_idx, size, (name_idx, value)*；元素必须按 name_idx 排序。"""
    data = self.image.data
    type_idx, pos = read_uleb(data, pos)
    size, pos = read_uleb(data, pos)
    elements = []
    for _ in range(size):
      name_idx, pos = read_uleb(data, pos)
      value_sink = _Sink()
      pos = self._encode_value(value_sink, pos)
      elements.append((self.string_map[name_idx], bytes(value_sink.buf)))
    elements.sort(key=lambda e: e[0])
    sink.uleb(self.type_map[type_idx])
    sink.uleb(len(elements))
    for name_idx, value in elements:
      sink.uleb(name_idx)
      sink.raw(value)
    return pos

  # --- 阶段 5：拼装 -----------------------------------------------------
  def _assemble(self) -> bytes:
    image = self.image
    self.data.align(4)
    map_off = self._data_offset()
    entries = [(K_HEADER_ITEM, 1, 0)]
    for item_type, name, size in (
        (K_STRING_ID_ITEM, 'string_ids', len(self.new_payloads)),
        (K_TYPE_ID_ITEM, 'type_ids', image.type_ids_size),
        (K_PROTO_ID_ITEM, 'proto_ids', image.proto_ids_size),
        (K_FIELD_ID_ITEM, 'field_ids', image.field_ids_size),
        (K_METHOD_ID_ITEM, 'method_ids', image.method_ids_size),
        (K_CLASS_DEF_ITEM, 'class_defs', image.class_defs_size),
        (K_CALL_SITE_ID_ITEM, 'call_site_ids', image.call_sites_size),
        (K_METHOD_HANDLE_ITEM, 'method_handles', image.method_handles_size)):
      if size:
        entries.append((item_type, size, self.table_offsets[name]))
    for item_type, offsets in self.sections.items():
      if offsets:
        entries.append((item_type, len(offsets), min(offsets)))
    entries.append((K_MAP_LIST, 1, map_off))
    entries.sort(key=lambda e: e[2])
    for i in range(1, len(entries)):
      if entries[i - 1][2] >= entries[i][2]:
        raise DexNamespaceError('internal: map entries are not strictly ordered by offset')
    map_sink = _Sink()
    map_sink.u32(len(entries))
    for item_type, size, offset in entries:
      map_sink.u16(item_type)
      map_sink.u16(0)
      map_sink.u32(size)
      map_sink.u32(offset)
    self.data.raw(bytes(map_sink.buf))
    data_bytes = bytes(self.data.buf)

    tables_len = (4 * len(self.new_payloads) + 4 * image.type_ids_size
                  + 12 * image.proto_ids_size + 8 * image.field_ids_size
                  + 8 * image.method_ids_size + 32 * image.class_defs_size
                  + 4 * image.call_sites_size + 8 * image.method_handles_size)
    header = bytearray(HEADER_SIZE)
    header[0:8] = DEX_MAGIC + b'%03d' % image.version + b'\x00'
    struct.pack_into('<I', header, 32, HEADER_SIZE + tables_len + len(data_bytes))
    struct.pack_into('<I', header, 36, HEADER_SIZE)
    struct.pack_into('<I', header, 40, ENDIAN_TAG)
    struct.pack_into('<I', header, 44, 0)
    struct.pack_into('<I', header, 48, 0)
    struct.pack_into('<I', header, 52, map_off)
    struct.pack_into('<I', header, 56, len(self.new_payloads))
    struct.pack_into('<I', header, 60, self.table_offsets['string_ids'])
    struct.pack_into('<I', header, 64, image.type_ids_size)
    struct.pack_into('<I', header, 68, self.table_offsets['type_ids'])
    struct.pack_into('<I', header, 72, image.proto_ids_size)
    struct.pack_into('<I', header, 76, self.table_offsets['proto_ids'])
    struct.pack_into('<I', header, 80, image.field_ids_size)
    struct.pack_into('<I', header, 84, self.table_offsets['field_ids'])
    struct.pack_into('<I', header, 88, image.method_ids_size)
    struct.pack_into('<I', header, 92, self.table_offsets['method_ids'])
    struct.pack_into('<I', header, 96, image.class_defs_size)
    struct.pack_into('<I', header, 100, self.table_offsets['class_defs'])
    struct.pack_into('<I', header, 104, len(data_bytes))
    struct.pack_into('<I', header, 108, self.data_off)

    out = bytearray(header)
    # 表（按 layout 顺序，紧接 header）
    string_ids = bytearray(4 * len(self.new_payloads))
    for new_idx in range(len(self.new_payloads)):
      struct.pack_into('<I', string_ids, new_idx * 4, self.string_offsets_new[new_idx])
    type_ids = bytearray(4 * image.type_ids_size)
    for new_idx, old_idx in enumerate(self.type_order):
      descriptor_idx = struct.unpack_from('<I', image.data, image.type_ids_off + old_idx * 4)[0]
      struct.pack_into('<I', type_ids, new_idx * 4, self.string_map[descriptor_idx])
    proto_ids = bytearray(12 * image.proto_ids_size)
    for new_idx, old_idx in enumerate(self.proto_order):
      shorty_idx, return_idx, params_off = image.protos[old_idx]
      struct.pack_into('<III', proto_ids, new_idx * 12,
                       self.string_map[shorty_idx], self.type_map[return_idx],
                       self._memo(K_TYPE_LIST, params_off) if params_off else 0)
    field_ids = bytearray(8 * image.field_ids_size)
    for new_idx, (class_idx, name_idx, type_idx, _old) in enumerate(self._field_entries):
      struct.pack_into('<HHI', field_ids, new_idx * 8, class_idx, type_idx, name_idx)
    method_ids = bytearray(8 * image.method_ids_size)
    for new_idx, (class_idx, name_idx, proto_idx, _old) in enumerate(self._method_entries):
      struct.pack_into('<HHI', method_ids, new_idx * 8, class_idx, proto_idx, name_idx)
    class_defs = bytearray(32 * image.class_defs_size)
    for new_idx, (_new_class_idx, old_idx) in enumerate(self._class_entries):
      class_idx, access, superclass_idx, interfaces_off, source_idx, annotations_off, \
        class_data_off, static_values_off = image.class_defs[old_idx]
      struct.pack_into(
        '<IIIIIIII', class_defs, new_idx * 32,
        self.type_map[class_idx], access,
        NO_INDEX if superclass_idx == NO_INDEX else self.type_map[superclass_idx],
        self._memo(K_TYPE_LIST, interfaces_off) if interfaces_off else 0,
        NO_INDEX if source_idx == NO_INDEX else self.string_map[source_idx],
        self._memo(K_ANNOTATIONS_DIRECTORY_ITEM, annotations_off) if annotations_off else 0,
        self._memo(K_CLASS_DATA_ITEM, class_data_off) if class_data_off else 0,
        self._memo(K_ENCODED_ARRAY_ITEM, static_values_off) if static_values_off else 0)
    call_site_ids = bytearray(4 * image.call_sites_size)
    for i in range(image.call_sites_size):
      off = image.call_site_offset(i)
      struct.pack_into('<I', call_site_ids, i * 4,
                       self._memo(K_ENCODED_ARRAY_ITEM, off) if off else 0)
    handles = bytearray(8 * image.method_handles_size)
    for i in range(image.method_handles_size):
      handle_type, _u1, member_idx, _u2 = image.method_handle(i)
      new_member_idx = (self._field_map_member(handle_type, member_idx))
      struct.pack_into('<HHHH', handles, i * 8, handle_type, 0, new_member_idx, 0)

    for table in (string_ids, type_ids, proto_ids, field_ids, method_ids, class_defs,
                  call_site_ids, handles):
      out += table
    out += data_bytes
    if len(out) != struct.unpack_from('<I', header, 32)[0]:
      raise DexNamespaceError('internal: file_size mismatch')
    signature = hashlib.sha1(bytes(out[32:])).digest()
    out[12:32] = signature
    checksum = zlib.adler32(bytes(out[12:])) & 0xFFFFFFFF
    struct.pack_into('<I', out, 8, checksum)
    return bytes(out)

  def _field_map_member(self, handle_type: int, member_idx: int) -> int:
    if handle_type in (0, 1, 2, 3):
      return self.field_map[member_idx]
    return self.method_map[member_idx]


def _walk_insns(units, patch=None):
  """按 opcode→format 走完 insns；patch(op, unit_index, units) 可就地改索引槽。"""
  i = 0
  n = len(units)
  while i < n:
    unit = units[i]
    if unit == 0x0100:
      # packed-switch-payload: ident, size, first_key, targets[size]
      if i + 3 >= n:
        raise DexNamespaceError('truncated packed-switch payload')
      i += 4 + 2 * units[i + 1]
      continue
    if unit == 0x0200:
      # sparse-switch-payload: ident, size, keys[size], targets[size]
      if i + 1 >= n:
        raise DexNamespaceError('truncated sparse-switch payload')
      i += 2 + 4 * units[i + 1]
      continue
    if unit == 0x0300:
      # fill-array-data-payload: ident, element_width, size(u32), data
      if i + 3 >= n:
        raise DexNamespaceError('truncated fill-array-data payload')
      width = units[i + 1]
      count = units[i + 2] | (units[i + 3] << 16)
      i += 4 + (width * count + 1) // 2
      continue
    op = unit & 0xFF
    size = _OPCODE_UNITS[op]
    if i + size > n:
      raise DexNamespaceError(f'truncated instruction at insn {i} (op 0x{op:02x})')
    if patch is not None:
      patch(op, i, units)
    i += size
  if i != n:
    raise DexNamespaceError(f'instruction stream ends at {i}, expected {n} code units')


# ---------------------------------------------------------------------------
# 对外 API
# ---------------------------------------------------------------------------
def parse_dex(data: bytes) -> _DexImage:
  return _DexImage(data)


def dex_summary(data: bytes) -> DexSummary:
  return _DexImage(data).summary()


_DETECT_CACHE = {}
_DETECT_CACHE_LIMIT = 16


def detect_namespace(data: bytes, kind: str = 'framework'):
  """探测 dex 自带的框架命名空间；探测不到返回 None。

  两条路径：
  1. 固定后缀快速路径（canonical 源）：`<pkg>/core/Albatross`
     / `<pkg>/agent/AlbatrossPlugin` / `<pkg>/app/agent/AppInjectAgent`；
  2. **候选命名空间 + 映射锚点**（类名/包段都映射后，固定后缀不再成立）：
     从 descriptor 取前 1/2 段作为候选 namespace，检查
     `map_relative(candidate, <anchor>)` 的映射描述符是否真的出现。这样不依赖
     canonical 子包段，也不依赖类简单名。framework kind 只看 class_defs（本 dex
     定义的类），plugin kind 看全部 type 引用（插件只引用框架类）。

  同一份 dex 在一次注入里会被探测多次（plan / framework_relative / status）；
  按内容 sha256 + 映射版本缓存结果，避免重复解析。只缓存 >=4KB 的输入，短的
  插件 dex 解析本身就很便宜。
  """
  key = None
  if isinstance(data, (bytes, bytearray)) and len(data) >= 4096:
    # dex 头里的 checksum(4B)+signature(20B) 已经由内容派生，拿它做 key 比
    # sha256 整个 2.8MB 快两个数量级；全 0（未签名/合成 dex）时不缓存。
    digest = bytes(data[8:40])
    if any(digest):
      key = (digest, len(data), kind, class_map.CLASS_MAP_VERSION,
             class_map._CLASS_NAME_MAP_VERSION, class_map._PACKAGE_MAP_VERSION)
      if key in _DETECT_CACHE:
        return _DETECT_CACHE[key]
  result = _detect_namespace_uncached(data, kind)
  if key is not None:
    if len(_DETECT_CACHE) >= _DETECT_CACHE_LIMIT:
      _DETECT_CACHE.pop(next(iter(_DETECT_CACHE)))
    _DETECT_CACHE[key] = result
  return result


def _detect_namespace_uncached(data: bytes, kind: str = 'framework'):
  image = _DexImage(data)
  suffixes = ((b'/core/Albatross',) if kind == 'framework' else
              (b'/agent/AlbatrossPlugin', b'/app/agent/AppInjectAgent'))
  # framework 只扫 class_defs（本 dex 定义的类）；plugin 的锚点是"引用"，必须
  # 扫全部 type。不要为 framework 先物化整张 type 表。
  if kind == 'framework':
    descriptors = _class_def_descriptors(image)
    scan = descriptors
  else:
    scan = image.type_descriptors
    descriptors = set(scan)
  for text in scan:
    if not text.startswith(b'L') or not text.endswith(b';'):
      continue
    body = text[1:-1]
    for suffix in suffixes:
      if body.endswith(suffix):
        return body[:-len(suffix)].replace(b'/', b'.').decode('utf-8')

  anchors = (('core/Albatross', 'agent/AlbatrossPlugin', 'app/agent/AppInjectAgent')
             if kind == 'framework' else
             ('agent/AlbatrossPlugin', 'app/agent/AppInjectAgent', 'core/Albatross'))
  # 只留真正的类描述符主体（bytes）；后续候选/锚点比较都在 bytes 上做。
  bodies = {text[1:-1] for text in descriptors
            if text.startswith(b'L') and text.endswith(b';')}
  # 先收集"前 1/2 段"的去重字节串，再统一 validate：app_agent 有 1400+ 个类，
  # 逐类 validate 两次会白跑 2800+ 次正则；实际候选只有几十个。
  raw_candidates = set()
  for body in bodies:
    segments = body.split(b'/')
    # depth 需要 depth + 1 < len(segments)（最后一段是类名）
    if len(segments) > 2:
      raw_candidates.add(segments[0])
    if len(segments) > 3:
      raw_candidates.add(b'.'.join(segments[:2]))
  candidates = set()
  for raw in raw_candidates:
    try:
      candidates.add(validate_namespace(raw.decode('utf-8')))
    except (DexNamespaceError, UnicodeDecodeError):
      continue
  counts = {}
  for candidate in candidates:
    prefix = candidate.replace('.', '/').encode('utf-8') + b'/'
    hits = sum(1 for anchor in anchors
               if prefix + class_map.map_relative(candidate, anchor).encode('utf-8')
               in bodies)
    if hits:
      counts[candidate] = hits
  if not counts:
    return None
  return max(counts.items(), key=lambda item: (item[1], item[0]))[0]


def framework_relative_types(agent_dex_datas) -> frozenset:
  """收集框架 dex 里定义的类（**canonical** 相对包路径，如 core/Albatross）。

  插件 dex 重写时用它判断"这个引用到底是不是框架类"，从而覆盖
  `qing.albatross.android.*` 这类不在 FRAMEWORK_SUBPACKAGES 里的框架类型。

  载荷本身可能已经是映射后的命名空间（A 档发布资产）：这里用 `class_map` 反推
  回 canonical（插件源码/预编译 dex 仍按 canonical 书写）；反推不到的类保持原相对
  路径（结构化规则仍能命中）。
  """
  result = set()
  for data in agent_dex_datas:
    if not data:
      continue
    image = _DexImage(data)
    namespace = detect_namespace(data, 'framework')
    if not namespace:
      continue
    prefix = namespace.replace('.', '/') + '/'
    inverse = None
    if not class_map.is_canonical(namespace):
      inverse = {}
      canonical_entries = list(class_map.framework_classes())
      for package in class_map.framework_packages():
        for generated in ('R', 'BuildConfig'):
          canonical_entries.append(package + '/' + generated)
      for canonical in canonical_entries:
        inverse[class_map.map_relative(namespace, canonical)] = canonical
    # 只取 class_defs（框架 dex 自己定义的类），不要 type_descriptors——后者含
    # 全部引用；embedded 构建里引用到的 demo/目标 app 类会被误当成框架类，插件
    # 重写时跟着改名。
    for descriptor in _class_def_descriptors(image):
      text = descriptor.decode('utf-8', 'replace')
      if not text.startswith('L') or not text.endswith(';'):
        continue
      body = text[1:-1]
      if not body.startswith(prefix):
        continue
      relative = body[len(prefix):]
      result.add(inverse.get(relative, relative) if inverse is not None else relative)
  return frozenset(result)


def rewrite_dex(data: bytes, target_namespace, *, source_namespace=None, kind: str = 'framework',
                framework_relative=None, rename_own_classes: bool = True,
                own_descriptors=None, own_packages=None,
                native_plan: NativeMethodPlan | None = None) -> bytes:
  """把 dex 重写到 target_namespace；source 自动探测。

  类简单名也按命名空间映射（`class_map`）：framework kind 改本 dex 定义的所有
  框架类；plugin kind 改框架引用 + 入口包（`own_packages`）内的插件自身类。

  rename_own_classes=False（带 .so 的插件）时，本 dex 自己定义的类保持原名，
  只改写对框架类的引用——`Java_<pkg>_<cls>_<method>` 静态导出因此不会失配。

  `native_plan` 是 P4（native 方法名）计划：即使 source == target，只要 dex 里
  还有 canonical 形态的 native 声明/引用，也会重建一次（只改 method_ids/引用）。
  """
  if kind not in ('framework', 'plugin'):
    raise DexNamespaceError(f'unknown dex kind {kind!r} (use framework or plugin)')
  native_plan = native_plan or NativeMethodPlan.empty()
  target = validate_namespace(target_namespace)
  image = _DexImage(data)
  source = source_namespace or detect_namespace(data, kind)
  if not source:
    raise DexNamespaceError(
      'cannot detect the framework namespace of this dex; pass source_namespace explicitly '
      f'(kind={kind})')
  source = validate_namespace(source)
  if native_plan:
    # 先拒绝"别的 seed 改写过"的输入：否则下面 needs=False 会原样返回当成功。
    assert_native_method_mapping_consistent(data, native_plan, kind=kind,
                                            source_namespace=source)
  needs_p4 = bool(native_plan) and dex_needs_native_method_rewrite(
    data, native_plan, kind=kind, source_namespace=source)
  if source == target and not needs_p4:
    return data
  class_descriptors = own_descriptors if own_descriptors is not None else (
    _class_def_descriptors(image))
  rewriter = _Rewriter(image, source, target, kind=kind,
                       framework_relative=framework_relative,
                       own_descriptors=class_descriptors,
                       rename_own_classes=rename_own_classes,
                       own_packages=own_packages,
                       native_plan=native_plan)
  try:
    result = rewriter.build()
    _verify_dex(result, list(rewriter.ordered_string_keys))
    if native_plan:
      verify_native_method_rewrite(result, native_plan, kind=kind,
                                   source_namespace=target)
  except DexNamespaceError:
    raise
  except (KeyError, IndexError, struct.error) as exc:
    # 输入 dex 本身有越界索引（不是我们能重建的对象）：给出可读错误，别抛裸 KeyError
    raise DexNamespaceError(f'malformed dex while rewriting: {exc!r}') from exc
  return result


def rewrite_class_name(dotted_name: str, source_namespace: str, target_namespace: str, *,
                       framework_relative=None, rename_own_classes: bool = True,
                       own_packages=None) -> str:
  """按与 dex 重写一致的规则映射一个点号类名（插件入口类）。

  * 框架类：按 canonical 相对路径映射简单名；
  * 插件自己的类（任意包）：rename_own_classes 时按 `class_map.map_fqcn` 映射，
    包不变；source 不是 canonical 时无法反推原名，保持不动（调用方应同命名空间
    直接复用，不做二次映射）。
  """
  source_namespace = validate_namespace(source_namespace)
  target_namespace = validate_namespace(target_namespace)
  text = str(dotted_name)
  if source_namespace == target_namespace or not text:
    return text
  if text.startswith(source_namespace + '.'):
    relative = text[len(source_namespace) + 1:]
    rel_slash = relative.replace('.', '/')
    package = text.rpartition('.')[0]
    is_own = bool(own_packages) and any(
      package == prefix or package.startswith(prefix + '.') for prefix in own_packages)
    if is_own:
      # 插件自己在框架包下的类（如 qing.albatross.plugin.app.*）：结构规则会把它
      # 当成框架类，必须按 own 语义处理（rename_own_classes 控制）。
      if not rename_own_classes or not class_map.is_canonical(source_namespace):
        return text
      target_rel = (rel_slash if class_map.is_canonical(target_namespace)
                    else class_map.map_relative(target_namespace, rel_slash))
      return target_namespace + '.' + target_rel.replace('/', '.')
    canonical = None
    if class_map.is_canonical(source_namespace):
      canonical = rel_slash
    else:
      known = (framework_relative if framework_relative is not None
               else class_map.framework_classes())
      inverse = {class_map.map_relative(source_namespace, item): item for item in known}
      canonical = inverse.get(rel_slash)
      if canonical is None:
        # 非 canonical 源里的 own 类：原名不可反推，保持不动
        return text
    is_framework = (class_map.is_framework_relative(canonical)
                    or (framework_relative and canonical in framework_relative))
    if not is_framework and not rename_own_classes:
      return text
    target_rel = (canonical if class_map.is_canonical(target_namespace)
                  else class_map.map_relative(target_namespace, canonical))
    return target_namespace + '.' + target_rel.replace('/', '.')
  if (not rename_own_classes or class_map.is_canonical(target_namespace)
      or not class_map.is_canonical(source_namespace)):
    # source 已是映射后的命名空间时无法反推作者原名：dex 路径同样不碰 own 类，
    # 这里也必须保持一致，否则 loader 会去找一个 dex 里不存在的第三个名字。
    return text
  return class_map.map_fqcn(target_namespace, text)


# ---------------------------------------------------------------------------
# 文件/归档级入口（客户端用）：改写到缓存目录，保留原 basename
# ---------------------------------------------------------------------------
CACHE_SCHEMA = 'v8'  # 重建器语义变化时 bump（v5: 子包段映射；v6: 泛型签名/大写类名
                     # 兜底/multi-dex own 并集/rewrite_class_name own 分支，见 e0e23ce；
                     # v7: own 类数组/泛型描述符 `[L...;` 改写，见 2026-11-18 vsim 修复；
                     # v8: P4 native 方法名 dex 重写（string 池扩充 + method_id 覆盖））
CACHE_KEEP_ENV = 'ALBATROSS_DEX_NAMESPACE_CACHE_KEEP'
CACHE_MIN_AGE_ENV = 'ALBATROSS_DEX_NAMESPACE_CACHE_MIN_AGE'
DEFAULT_CACHE_KEEP = 16
DEFAULT_CACHE_MIN_AGE = 600

_REBUILDER_FINGERPRINT_CACHE = {}


def rebuilder_fingerprint() -> str:
  """重建器自身源码指纹（dex_namespace + class_map）：语义改动自动失效旧缓存。

  缓存条目是"输入 dex 字节 + 这套映射算法"的纯函数结果。算法改了而 key 不变，
  旧产物会继续被推送（e0e23ce 修了泛型签名/大写类名兜底但没 bump CACHE_SCHEMA，
  升级机器会一直命中半映射的旧条目）——人肉记得 bump 不可靠，这里把源码指纹并进 key。
  """
  cached = _REBUILDER_FINGERPRINT_CACHE.get('value')
  if cached is not None:
    return cached
  digest = hashlib.sha256()
  for module in (sys.modules.get(__name__), class_map):
    path = getattr(module, '__file__', None)
    try:
      with open(path, 'rb') as fp:
        digest.update(hashlib.sha256(fp.read()).digest())
    except (OSError, TypeError):
      digest.update(b'?')
  value = digest.hexdigest()[:16]
  _REBUILDER_FINGERPRINT_CACHE['value'] = value
  return value


def cache_dir() -> str:
  """当前缓存根（`<root>/<schema>`），供 CLI 自省/清理用。"""
  return _cache_root()


def _cache_root() -> str:
  root = os.environ.get('ALBATROSS_DEX_NAMESPACE_CACHE')
  if not root:
    root = os.path.join(os.path.expanduser('~'), '.cache', 'albatross', 'dex-namespace')
  return os.path.join(root, CACHE_SCHEMA)


def _env_int(name: str, default: int) -> int:
  try:
    return int(os.environ.get(name, default))
  except (TypeError, ValueError):
    return default


def _read_meta(directory: str) -> dict:
  meta_path = os.path.join(directory, 'namespace.json')
  try:
    import json
    with open(meta_path, 'r', encoding='utf-8') as fp:
      value = json.load(fp)
    return value if isinstance(value, dict) else {}
  except (OSError, ValueError):
    return {}


def _prune_cache(root: str, protected=()):
  """只留最近 N 个命名空间产物（默认 16），且不删刚写入的条目。

  每次 `--random-namespace` 都会新增一个 ~2.8MB 的 agent dex；不修剪的话长期
  反复注入会把缓存撑到 GB 级。MIN_AGE 保护"别的进程刚写完、正在推送"的条目。

  `protected` 是 `(target_namespace, input_sha256)` 集合：**被某台设备的命名空间记录
  钉住的条目永不淘汰**。否则活动命名空间数超过 KEEP 时，按顺序 set 会变成"每次 miss
  淘汰最老的一个、下次又 miss"的抖动（每台设备每次都得重建）。
  """
  keep = _env_int(CACHE_KEEP_ENV, DEFAULT_CACHE_KEEP)
  if keep <= 0:
    return
  protected = frozenset(protected or ())
  min_age = _env_int(CACHE_MIN_AGE_ENV, DEFAULT_CACHE_MIN_AGE)
  try:
    import time
    children = [child for child in os.listdir(root)
                if os.path.isdir(os.path.join(root, child))]
  except OSError:
    return
  now = time.time()
  entries = []
  for name in children:
    path = os.path.join(root, name)
    meta = os.path.join(path, 'namespace.json')
    try:
      # 目录在写入前就创建了，取"目录/元数据里较新的时间"：另一进程刚建好目录、
      # 还没写 meta 时不会被当成老条目删掉。
      mtimes = [os.path.getmtime(path)]
      if os.path.isfile(meta):
        mtimes.append(os.path.getmtime(meta))
      mtime = max(mtimes)
    except OSError:
      mtime = 0.0
    entries.append((mtime, path))
  entries.sort(key=lambda item: item[0], reverse=True)
  for index, (mtime, path) in enumerate(entries):
    if index < keep or now - mtime < min_age:
      continue
    meta = _read_meta(path)
    if protected and (meta.get('target'), meta.get('input_sha256')) in protected:
      continue
    import shutil
    shutil.rmtree(path, ignore_errors=True)


def _read_artifact_datas(data: bytes):
  """raw dex -> [data]；zip -> [classes*.dex 内容...]（其它条目忽略）。"""
  if data[:4] == DEX_MAGIC:
    return [data]
  import io
  import zipfile
  try:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
      names = [name for name in archive.namelist()
               if name.startswith('classes') and name.endswith('.dex')]
      if not names:
        raise DexNamespaceError('archive contains no classes*.dex entry')
      return [archive.read(name) for name in names]
  except zipfile.BadZipFile as exc:
    raise DexNamespaceError(f'not a raw dex or a zip archive: {exc}') from exc


def detect_artifact_namespace(path_or_bytes, kind: str = 'framework'):
  data = path_or_bytes
  if isinstance(data, (str, os.PathLike)):
    with open(data, 'rb') as fp:
      data = fp.read()
  detected = []
  for index, dex in enumerate(_read_artifact_datas(data)):
    try:
      namespace = detect_namespace(dex, kind)
    except DexNamespaceError:
      namespace = None
    if namespace:
      detected.append((index, validate_namespace(namespace)))
  if not detected:
    return None
  source = detected[0][1]
  if any(namespace != source for _index, namespace in detected):
    detail = ', '.join(
      f'classes.dex[{index}]={namespace}' for index, namespace in detected)
    raise DexNamespaceError(
      f'artifact mixes framework namespaces ({detail}); refusing to rewrite it — '
      f'rebuild the artifact from a consistent source')
  return source


def _artifact_source_namespace(datas, kind: str, source_namespace=None, *, label='artifact'):
  """选定整份 artifact 的 source namespace，并拒绝混杂命名空间的 multi-dex。

  完全没有框架引用、探测不到 namespace 的 dex 可以豁免（常见启动壳）；但只要
  多个 dex 都能探测到框架命名空间，就必须一致。否则按第一个 namespace 重写会
  产出半改写 zip，跨 dex 引用在运行期才炸。
  """
  detected = []
  for index, dex in enumerate(datas):
    namespace = detect_namespace(dex, kind)
    if namespace:
      detected.append((index, validate_namespace(namespace)))
  if source_namespace:
    source = validate_namespace(source_namespace)
  elif detected:
    source = detected[0][1]
  else:
    return None
  mismatched = [(index, namespace) for index, namespace in detected if namespace != source]
  if mismatched:
    detail = ', '.join(
      f'classes.dex[{index}]={namespace}' for index, namespace in detected)
    raise DexNamespaceError(
      f'{label} mixes framework namespaces ({detail}); refusing to rewrite it — '
      f'rebuild the artifact from a consistent source')
  return source


def _own_descriptors_of(datas) -> frozenset:
  """multi-dex 时"插件自己定义的类"跨全部 dex 取并集（保守模式用）。"""
  result = set()
  for dex in datas:
    result |= _class_def_descriptors(_DexImage(dex))
  return frozenset(result)


def _rewrite_zip(data: bytes, target: str, *, kind: str, source_namespace=None,
                 framework_relative=None, rename_own_classes=True,
                 own_descriptors=None, own_packages=None,
                 native_plan: NativeMethodPlan | None = None) -> bytes:
  import io
  import zipfile
  source = io.BytesIO()
  with zipfile.ZipFile(io.BytesIO(data)) as archive, zipfile.ZipFile(source, 'w') as out:
    for info in archive.infolist():
      payload = archive.read(info.filename)
      if info.filename.startswith('classes') and info.filename.endswith('.dex'):
        payload = rewrite_dex(payload, target, source_namespace=source_namespace, kind=kind,
                              framework_relative=framework_relative,
                              rename_own_classes=rename_own_classes,
                              own_descriptors=own_descriptors,
                              own_packages=own_packages,
                              native_plan=native_plan)
      out.writestr(info, payload)
  return source.getvalue()


def rewrite_artifact(data: bytes, target_namespace, *, kind: str = 'framework',
                     source_namespace=None, framework_relative=None,
                     rename_own_classes: bool = True, own_packages=None,
                     native_plan: NativeMethodPlan | None = None) -> bytes:
  """raw dex 或 zip（apk/jar）整体改写；zip 只改 classes*.dex，其它条目原样保留。"""
  native_plan = native_plan or NativeMethodPlan.empty()
  target = validate_namespace(target_namespace)
  datas = _read_artifact_datas(data)
  source = _artifact_source_namespace(
    datas, kind, source_namespace, label='artifact')
  if not source:
    raise DexNamespaceError(
      'cannot detect the framework namespace of this artifact; pass source_namespace explicitly')
  if native_plan:
    for dex in datas:
      assert_native_method_mapping_consistent(dex, native_plan, kind=kind,
                                              source_namespace=source)
  needs_p4 = bool(native_plan) and any(
    dex_needs_native_method_rewrite(dex, native_plan, kind=kind, source_namespace=source)
    for dex in datas)
  if source == target and not needs_p4:
    return data
  # plugin 多 dex：own 类集合必须跨全部 dex 取并集。否则 A dex 定义的类在 B dex
  # 里只被包规则改了包、类名没改（cross-dex 引用半映射，运行期 NoClassDefFound）。
  own = _own_descriptors_of(datas) if kind == 'plugin' else None
  if data[:4] == DEX_MAGIC:
    return rewrite_dex(data, target, source_namespace=source, kind=kind,
                       framework_relative=framework_relative,
                       rename_own_classes=rename_own_classes, own_descriptors=own,
                       own_packages=own_packages, native_plan=native_plan)
  return _rewrite_zip(data, target, kind=kind, source_namespace=source,
                      framework_relative=framework_relative,
                      rename_own_classes=rename_own_classes,
                      own_descriptors=own, own_packages=own_packages,
                      native_plan=native_plan)


def prepare_artifact(input_path, target_namespace, *, kind: str = 'framework',
                     source_namespace=None, framework_relative=None,
                     rename_own_classes: bool = True, cache_root=None,
                     protected=None, own_packages=None,
                     native_plan: NativeMethodPlan | None = None) -> str:
  """把 input 改写到 target 并落到内容寻址缓存；返回可直接推送的本地路径。

  缓存键含输入内容 + 源/目标命名空间 + kind + rename 标志 + 类名映射版本 +
  own_packages + P4 方法映射指纹，因此同一份载荷反复注入不同命名空间不会互相
  覆盖，重复注入直接命中；换 seed/映射也不会复用旧产物。
  """
  native_plan = native_plan or NativeMethodPlan.empty()
  with open(input_path, 'rb') as fp:
    data = fp.read()
  target = validate_namespace(target_namespace)
  datas = _read_artifact_datas(data)
  source = _artifact_source_namespace(
    datas, kind, source_namespace, label=input_path)
  if not source:
    raise DexNamespaceError(
      f'cannot detect the framework namespace of {input_path} (kind={kind})')
  if native_plan:
    for dex in datas:
      assert_native_method_mapping_consistent(dex, native_plan, kind=kind,
                                              source_namespace=source)
  needs_p4 = bool(native_plan) and any(
    dex_needs_native_method_rewrite(dex, native_plan, kind=kind, source_namespace=source)
    for dex in datas)
  if source == target and not needs_p4:
    return os.path.abspath(input_path)
  digest = hashlib.sha256()
  digest.update(b'dex-namespace-' + CACHE_SCHEMA.encode())
  digest.update(b'\0rebuilder' + rebuilder_fingerprint().encode('ascii'))
  digest.update(b'\0' + kind.encode() + b'\0' + source.encode() + b'\0' + target.encode())
  digest.update(b'\0' + (b'own' if rename_own_classes else b'refs'))
  digest.update(b'\0cmap' + str(class_map.CLASS_MAP_VERSION).encode('ascii'))
  # 子版本/框架类清单也决定映射结果：只 bump 子版本或重新生成 framework_classes.py
  # 时输出字节会变，不进 key 会命中旧缓存。
  digest.update(b'\0cmap-class' + str(
    getattr(class_map, '_CLASS_NAME_MAP_VERSION', 0)).encode('ascii'))
  digest.update(b'\0cmap-pkg' + str(
    getattr(class_map, '_PACKAGE_MAP_VERSION', 0)).encode('ascii'))
  digest.update(b'\0fw\0' + hashlib.sha256(
    ('\0'.join(sorted(class_map.framework_classes())) + '\0'
     + '\0'.join(sorted(class_map.framework_packages()))).encode('utf-8')).digest())
  if own_packages:
    digest.update(b'\0ownp\0' + hashlib.sha256(
      b'\0'.join(sorted(item.encode('utf-8') for item in own_packages))).digest())
  # 插件重写还取决于"哪些类算框架类"（framework_relative）：框架载荷升级后这个集合
  # 会变，不进 key 会命中旧产物。
  if framework_relative:
    digest.update(b'\0rel\0' + hashlib.sha256(
      b'\0'.join(sorted(item.encode('utf-8') for item in framework_relative))).digest())
  if native_plan:
    digest.update(b'\0p4\0' + native_plan.fingerprint().encode('ascii'))
  digest.update(b'\0' + hashlib.sha256(data).digest())
  key = digest.hexdigest()
  root = cache_root or _cache_root()
  directory = os.path.join(root, key)
  basename = os.path.basename(input_path) or 'artifact.dex'
  destination = os.path.join(directory, basename)
  meta_path = os.path.join(directory, 'namespace.json')
  if os.path.isfile(destination) and os.path.isfile(meta_path):
    # 命中也要防"缓存文件被截断/改坏"：大小 + sha256 与 meta 对不上就重建
    try:
      import json
      with open(meta_path, 'r', encoding='utf-8') as fp:
        cached_meta = json.load(fp)
      with open(destination, 'rb') as fp:
        cached_bytes = fp.read()
      if (cached_meta.get('output_sha256') == hashlib.sha256(cached_bytes).hexdigest()
          and cached_meta.get('output_size') == len(cached_bytes)):
        # 命中即"最近使用"：修剪按 meta mtime 排，不刷新的话常用的老条目会被
        # 后来新建的命名空间挤掉（KEEP=16）。best-effort，只读缓存也不影响功能。
        try:
          os.utime(meta_path, None)
        except OSError:
          pass
        return destination
    except (OSError, ValueError):
      pass
  output = rewrite_artifact(data, target, kind=kind, source_namespace=source,
                            framework_relative=framework_relative,
                            rename_own_classes=rename_own_classes,
                            own_packages=own_packages,
                            native_plan=native_plan)
  os.makedirs(directory, exist_ok=True)
  tmp = f'{destination}.tmp{os.getpid()}'
  with open(tmp, 'wb') as fp:
    fp.write(output)
  os.replace(tmp, destination)
  meta = {
    'schema': CACHE_SCHEMA, 'source': source, 'target': target, 'kind': kind,
    'rename_own_classes': bool(rename_own_classes),
    'class_map_version': class_map.CLASS_MAP_VERSION,
    'own_packages': list(own_packages or ()),
    'p4_fingerprint': native_plan.fingerprint() if native_plan else '',
    'input_sha256': hashlib.sha256(data).hexdigest(),
    'output_sha256': hashlib.sha256(output).hexdigest(),
    'output_size': len(output),
    'input': os.path.abspath(input_path),
  }
  tmp = f'{meta_path}.tmp{os.getpid()}'
  with open(tmp, 'w', encoding='utf-8') as fp:
    import json
    json.dump(meta, fp, ensure_ascii=False, indent=1, sort_keys=True)
    fp.write('\n')
  os.replace(tmp, meta_path)
  _prune_cache(root, protected)
  return destination


# ---------------------------------------------------------------------------
# 校验（fail-closed）：把重建结果按 ART 的判据逐表查一遍
# ---------------------------------------------------------------------------
def cache_entries(cache_root=None) -> list:
  """列出重建缓存条目（按最近使用排序）。找不到 root 时返回空列表。"""
  root = cache_root or _cache_root()
  result = []
  try:
    names = os.listdir(root)
  except OSError:
    return result
  for name in names:
    path = os.path.join(root, name)
    if not os.path.isdir(path):
      continue
    meta = _read_meta(path)
    try:
      import time
      mtime = max(os.path.getmtime(path),
                  os.path.getmtime(os.path.join(path, 'namespace.json'))
                  if os.path.isfile(os.path.join(path, 'namespace.json')) else 0)
    except OSError:
      mtime = 0
    result.append({
      'key': name,
      'path': path,
      'target': meta.get('target'),
      'source': meta.get('source'),
      'kind': meta.get('kind'),
      'input': meta.get('input'),
      'input_sha256': meta.get('input_sha256'),
      'size': meta.get('output_size'),
      'mtime': mtime,
    })
  result.sort(key=lambda item: item['mtime'], reverse=True)
  return result


def clear_cache(target=None, cache_root=None) -> tuple:
  """删除缓存条目：`target=None` 清全部，否则只清该目标命名空间的条目。

  返回 `(删除条目数, 释放字节数)`。纯缓存：删掉后下次 set 会透明重建。
  """
  import shutil
  removed = 0
  freed = 0
  for entry in cache_entries(cache_root):
    if target is not None and entry.get('target') != target:
      continue
    size = entry.get('size') or 0
    shutil.rmtree(entry['path'], ignore_errors=True)
    if not os.path.isdir(entry['path']):
      removed += 1
      freed += size
  return removed, freed


def verify_dex(data: bytes) -> DexSummary:
  return _verify_dex(data, None)


def _verify_dex(data: bytes, string_keys=None) -> DexSummary:
  """string_keys：按**新** string_id 顺序的 UTF-16 code unit 元组；重建器刚算过就复用。"""
  image = _DexImage(data)
  _verify_checksum(image)
  _verify_strings(image, string_keys)
  _verify_types(image)
  _verify_protos(image)
  _verify_fields(image)
  _verify_methods(image)
  _verify_class_defs(image)
  _verify_encoded_arrays_in_tables(image)
  _verify_map(image)
  return image.summary()


def _verify_checksum(image: _DexImage):
  signature = hashlib.sha1(image.data[32:]).digest()
  if signature != image.signature:
    raise DexNamespaceError('dex signature mismatch')
  checksum = zlib.adler32(image.data[12:]) & 0xFFFFFFFF
  if checksum != image.checksum:
    raise DexNamespaceError('dex checksum mismatch')


def _verify_strings(image: _DexImage, string_keys=None):
  previous = None
  seen = set()
  for index, offset in enumerate(image.string_offsets):
    if offset < image.data_off or offset >= image.file_size:
      raise DexNamespaceError(f'string_data_item {index} offset {offset} outside data section')
    payload, declared_length, _end = image.read_string_payload(offset)
    key = string_keys[index] if string_keys is not None else mutf8_code_units(payload)
    actual_length = len(key)
    if declared_length != actual_length:
      raise DexNamespaceError(
        f'string {index} declares utf16 length {declared_length}, actual {actual_length}')
    if previous is not None and previous >= key:
      raise DexNamespaceError(f'string_ids are not strictly sorted at index {index}')
    if key in seen:
      raise DexNamespaceError(f'duplicate string at index {index}')
    seen.add(key)
    previous = key


_VALID_EXTRA_DESCRIPTORS = frozenset(
  {b'B', b'C', b'D', b'F', b'I', b'J', b'S', b'V', b'Z'})


def _verify_types(image: _DexImage):
  previous = -1
  for index in range(image.type_ids_size):
    descriptor_idx = struct.unpack_from('<I', image.data, image.type_ids_off + index * 4)[0]
    if descriptor_idx >= image.string_ids_size:
      raise DexNamespaceError(f'type_id {index} descriptor_idx out of range')
    if descriptor_idx <= previous:
      raise DexNamespaceError(f'type_ids are not strictly sorted at index {index}')
    previous = descriptor_idx
    descriptor = image.string(descriptor_idx)
    if not descriptor or descriptor[:1] not in (b'L', b'[') \
        and descriptor not in _VALID_EXTRA_DESCRIPTORS:
      raise DexNamespaceError(f'type_id {index} has an invalid descriptor {descriptor!r}')


def _shorty_char(descriptor: bytes) -> str:
  if descriptor.startswith(b'['):
    return 'L'
  return {b'L': 'L', b'V': 'V', b'Z': 'Z', b'B': 'B', b'S': 'S', b'C': 'C',
          b'I': 'I', b'J': 'J', b'F': 'F', b'D': 'D'}.get(descriptor[:1], 'L')


def _verify_protos(image: _DexImage):
  previous = None
  for index, (shorty_idx, return_idx, params_off) in enumerate(image.protos):
    if return_idx >= image.type_ids_size:
      raise DexNamespaceError(f'proto_id {index} return type out of range')
    params = image.read_type_list(params_off) if params_off else []
    for param in params:
      if param >= image.type_ids_size:
        raise DexNamespaceError(f'proto_id {index} parameter type out of range')
    if shorty_idx >= image.string_ids_size:
      raise DexNamespaceError(f'proto_id {index} shorty out of range')
    expected = (_shorty_char(image.type_descriptor(return_idx))
                + ''.join(_shorty_char(image.type_descriptor(t)) for t in params)).encode('ascii')
    if image.string(shorty_idx) != expected:
      raise DexNamespaceError(
        f'proto_id {index} shorty {image.string(shorty_idx)!r} != {expected!r}')
    key = (return_idx, tuple(params))
    if previous is not None and key <= previous:
      raise DexNamespaceError(f'proto_ids out of order at {index}')
    previous = key


def _verify_fields(image: _DexImage):
  previous = None
  for index, (class_idx, type_idx, name_idx) in enumerate(image.fields):
    if class_idx >= image.type_ids_size or type_idx >= image.type_ids_size:
      raise DexNamespaceError(f'field_id {index} type index out of range')
    if name_idx >= image.string_ids_size:
      raise DexNamespaceError(f'field_id {index} name index out of range')
    key = (class_idx, name_idx, type_idx)
    if previous is not None and key <= previous:
      raise DexNamespaceError(f'field_ids out of order at {index}')
    previous = key


def _verify_methods(image: _DexImage):
  previous = None
  for index, (class_idx, proto_idx, name_idx) in enumerate(image.methods):
    if class_idx >= image.type_ids_size:
      raise DexNamespaceError(f'method_id {index} class index out of range')
    if proto_idx >= image.proto_ids_size:
      raise DexNamespaceError(f'method_id {index} proto index out of range')
    if name_idx >= image.string_ids_size:
      raise DexNamespaceError(f'method_id {index} name index out of range')
    key = (class_idx, name_idx, proto_idx)
    if previous is not None and key <= previous:
      raise DexNamespaceError(f'method_ids out of order at {index}')
    previous = key


def _verify_class_defs(image: _DexImage):
  # ART 对 class_defs 不查 class_idx 排序，但 **037+** 要求"父类/接口先于子类"
  # （kClassDefinitionOrderEnforcedVersion=37，dex_file_verifier.cc:2744-2790）。
  # 我们按原顺序发射，d8 产物本来满足；这里按 ART 口径复核，避免以后又"顺手排序"。
  enforce_order = image.version >= 37
  defined_at = {cd[0]: index for index, cd in enumerate(image.class_defs)}
  seen = set()
  for index, class_def in enumerate(image.class_defs):
    class_idx, _access, superclass_idx, interfaces_off, source_idx, annotations_off, \
      class_data_off, static_values_off = class_def
    if class_idx >= image.type_ids_size:
      raise DexNamespaceError(f'class_def {index} class_idx out of range')
    if class_idx in seen:
      raise DexNamespaceError(f'class_def {index} redefines type {class_idx}')
    seen.add(class_idx)
    if superclass_idx != NO_INDEX and superclass_idx >= image.type_ids_size:
      raise DexNamespaceError(f'class_def {index} superclass out of range')
    if enforce_order and superclass_idx != NO_INDEX:
      if superclass_idx == class_idx:
        raise DexNamespaceError(f'class_def {index} inherits from itself')
      super_at = defined_at.get(superclass_idx)
      if super_at is not None and super_at > index:
        raise DexNamespaceError(
          f'class_def {index} is defined before its superclass (dex {image.version})')
    if source_idx != NO_INDEX and source_idx >= image.string_ids_size:
      raise DexNamespaceError(f'class_def {index} source_file out of range')
    if interfaces_off:
      for type_idx in image.read_type_list(interfaces_off):
        if type_idx >= image.type_ids_size:
          raise DexNamespaceError(f'class_def {index} interface type out of range')
        if enforce_order:
          if type_idx == class_idx:
            raise DexNamespaceError(f'class_def {index} implements itself')
          interface_at = defined_at.get(type_idx)
          if interface_at is not None and interface_at > index:
            raise DexNamespaceError(
              f'class_def {index} is defined before its interface (dex {image.version})')
    if class_data_off:
      _verify_class_data(image, class_data_off)
    if annotations_off:
      _verify_annotations_directory(image, annotations_off)
    if static_values_off:
      _verify_encoded_array(image, static_values_off)


def _verify_class_data(image: _DexImage, offset):
  data = image.read_class_data(offset)
  # ART 的 CheckOrder 只拒绝 curr < prev，且 prev 从 0 起 —— 首项可以是 0
  # （d8 产出的 $$ExternalSyntheticLambda 类就有 field_idx 0 的实例字段）。
  for group in ('static_fields', 'instance_fields'):
    previous = 0
    for index, _access in data[group]:
      if index >= image.field_ids_size:
        raise DexNamespaceError(f'class_data field index {index} out of range')
      if index < previous:
        raise DexNamespaceError('class_data fields are out of order')
      previous = index
  for group in ('direct_methods', 'virtual_methods'):
    previous = 0
    for index, _access, code_off in data[group]:
      if index >= image.method_ids_size:
        raise DexNamespaceError(f'class_data method index {index} out of range')
      if index < previous:
        raise DexNamespaceError('class_data methods are out of order')
      previous = index
      if code_off:
        _verify_code_item(image, code_off)


def _verify_code_item(image: _DexImage, offset):
  code = image.read_code_item(offset)
  handlers = code['handlers']
  if handlers:
    known = {old for old, _size, _pairs, _catch in handlers['handlers']}
    for start_addr, insn_count, handler_off in handlers['tries']:
      if start_addr + insn_count > code['insns_size']:
        raise DexNamespaceError(f'code_item at {offset} has a try range outside insns')
      if handler_off not in known:
        raise DexNamespaceError(f'code_item at {offset} references unknown handler {handler_off}')
    for _old, _size, pairs, _catch in handlers['handlers']:
      for type_idx, _address in pairs:
        if type_idx >= image.type_ids_size:
          raise DexNamespaceError('catch handler type index out of range')
  if code['debug_info_off']:
    _verify_debug_info(image, code['debug_info_off'])

  def check(op, index, units):
    refs = INDEX_REFS.get(op)
    if not refs:
      return
    for unit_index, kind, width in refs:
      if width == 16:
        value = units[index + unit_index]
      else:
        value = units[index + unit_index] | (units[index + unit_index + 1] << 16)
      if value >= _index_limit(image, kind):
        raise DexNamespaceError(
          f'instruction at insn {index} (op 0x{op:02x}) has an out-of-range {kind} index {value}')

  _walk_insns(list(code['insns']), check)


def _index_limit(image: _DexImage, kind: str) -> int:
  if kind == _STRING:
    return image.string_ids_size
  if kind == _TYPE:
    return image.type_ids_size
  if kind == _FIELD:
    return image.field_ids_size
  if kind == _METHOD:
    return image.method_ids_size
  if kind == _PROTO:
    return image.proto_ids_size
  if kind == _CALL_SITE:
    return image.call_sites_size
  if kind == _METHOD_HANDLE:
    return image.method_handles_size
  raise DexNamespaceError(f'unknown index kind {kind!r}')


def _verify_debug_info(image: _DexImage, offset):
  _line_start, param_names, ops = image.read_debug_info(offset)
  for value in param_names:
    if value and value - 1 >= image.string_ids_size:
      raise DexNamespaceError('debug_info parameter name out of range')
  for op, arg in ops:
    if op in (0x03, 0x04):
      _reg, name, typ, sig = arg
      if name and name - 1 >= image.string_ids_size:
        raise DexNamespaceError('debug_info local name out of range')
      if typ and typ - 1 >= image.type_ids_size:
        raise DexNamespaceError('debug_info local type out of range')
      if op == 0x04 and sig and sig - 1 >= image.string_ids_size:
        raise DexNamespaceError('debug_info local signature out of range')
    elif op == 0x09 and arg and arg - 1 >= image.string_ids_size:
      raise DexNamespaceError('debug_info file name out of range')


def _verify_annotations_directory(image: _DexImage, offset):
  class_ann, fields, methods, params = image.read_annotations_directory(offset)
  if class_ann:
    _verify_annotation_set(image, class_ann)
  previous = -1
  for field_idx, ann_off in fields:
    if field_idx >= image.field_ids_size:
      raise DexNamespaceError('annotations_directory field index out of range')
    if field_idx <= previous:
      raise DexNamespaceError('annotations_directory fields out of order')
    previous = field_idx
    if ann_off:
      _verify_annotation_set(image, ann_off)
  previous = -1
  for method_idx, ann_off in methods:
    if method_idx >= image.method_ids_size:
      raise DexNamespaceError('annotations_directory method index out of range')
    if method_idx <= previous:
      raise DexNamespaceError('annotations_directory methods out of order')
    previous = method_idx
    if ann_off:
      _verify_annotation_set(image, ann_off)
  previous = -1
  for method_idx, ref_off in params:
    if method_idx >= image.method_ids_size:
      raise DexNamespaceError('annotations_directory parameter method index out of range')
    if method_idx <= previous:
      raise DexNamespaceError('annotations_directory parameters out of order')
    previous = method_idx
    if ref_off:
      for set_off in image.read_annotation_set_ref_list(ref_off):
        if set_off:
          _verify_annotation_set(image, set_off)


def _verify_annotation_set(image: _DexImage, offset):
  previous = -1
  for item_off in image.read_annotation_set(offset):
    if not item_off:
      raise DexNamespaceError('annotation_set entry is a null offset')
    _visibility, type_idx, _pos = image.read_annotation_item(item_off)
    if type_idx >= image.type_ids_size:
      raise DexNamespaceError('annotation type index out of range')
    if type_idx <= previous:
      raise DexNamespaceError('annotation_set entries are not ordered by annotation type')
    previous = type_idx
    _verify_annotation_item(image, item_off)


def _verify_annotation_item(image: _DexImage, offset):
  _visibility, _type_idx, _pos = image.read_annotation_item(offset)
  _verify_encoded_annotation(image, offset + 1)


def _verify_encoded_annotation(image: _DexImage, pos):
  type_idx, pos = read_uleb(image.data, pos)
  if type_idx >= image.type_ids_size:
    raise DexNamespaceError('encoded_annotation type index out of range')
  size, pos = read_uleb(image.data, pos)
  previous = -1
  for _ in range(size):
    name_idx, pos = read_uleb(image.data, pos)
    if name_idx >= image.string_ids_size:
      raise DexNamespaceError('encoded_annotation element name out of range')
    if name_idx <= previous:
      raise DexNamespaceError('encoded_annotation elements are not ordered by name')
    previous = name_idx
    pos = _verify_encoded_value(image, pos)


def _verify_encoded_value(image: _DexImage, pos):
  data = image.data
  header = data[pos]
  pos += 1
  value_type = header & 0x1F
  value_arg = header >> 5
  if value_type == VALUE_ARRAY:
    size, pos = read_uleb(data, pos)
    for _ in range(size):
      pos = _verify_encoded_value(image, pos)
    return pos
  if value_type == VALUE_ANNOTATION:
    return _verify_encoded_annotation(image, pos)
  if value_type in (VALUE_NULL, VALUE_BOOLEAN):
    return pos
  width = value_arg + 1
  raw = data[pos:pos + width]
  if len(raw) != width:
    raise DexNamespaceError('truncated encoded_value')
  kind = VALUE_INDEX_KIND.get(value_type)
  if kind is not None:
    value = int.from_bytes(raw, 'little')
    if value >= _index_limit(image, kind):
      raise DexNamespaceError(f'encoded_value {kind} index {value} out of range')
  return pos + width


def _verify_encoded_array(image: _DexImage, offset):
  size, pos = read_uleb(image.data, offset)
  for _ in range(size):
    pos = _verify_encoded_value(image, pos)


def _verify_encoded_arrays_in_tables(image: _DexImage):
  for i in range(image.call_sites_size):
    off = image.call_site_offset(i)
    if off:
      _verify_encoded_array(image, off)


def _verify_map(image: _DexImage):
  offset = image.map_off
  if offset + 4 > len(image.data):
    raise DexNamespaceError('map_list offset out of bounds')
  count = struct.unpack_from('<I', image.data, offset)[0]
  if offset + 4 + count * 12 > len(image.data):
    raise DexNamespaceError('map_list runs past end of file')
  last_offset = -1
  seen_types = set()
  for i in range(count):
    item_type, _unused, _size, item_off = struct.unpack_from('<HHII', image.data, offset + 4 + i * 12)
    if item_off <= last_offset:
      raise DexNamespaceError(f'map_list entries are not strictly ordered (index {i})')
    if item_off >= image.file_size:
      raise DexNamespaceError(f'map_list entry {i} points past end of file')
    if item_type in seen_types:
      raise DexNamespaceError(f'duplicate map_list section type 0x{item_type:04x}')
    seen_types.add(item_type)
    last_offset = item_off
    expected = {
      K_STRING_ID_ITEM: image.string_ids_off,
      K_TYPE_ID_ITEM: image.type_ids_off,
      K_PROTO_ID_ITEM: image.proto_ids_off,
      K_FIELD_ID_ITEM: image.field_ids_off,
      K_METHOD_ID_ITEM: image.method_ids_off,
      K_CLASS_DEF_ITEM: image.class_defs_off,
      K_CALL_SITE_ID_ITEM: image.call_sites_off,
      K_METHOD_HANDLE_ITEM: image.method_handles_off,
    }.get(item_type)
    if expected is not None and item_off != expected:
      raise DexNamespaceError(
        f'map_list entry 0x{item_type:04x} offset {item_off} != table offset {expected}')
  if K_MAP_LIST not in seen_types:
    raise DexNamespaceError('map_list is missing its own entry')
  if K_HEADER_ITEM not in seen_types:
    raise DexNamespaceError('map_list is missing the header entry')
