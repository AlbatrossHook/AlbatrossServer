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
"""命名空间 -> 包段 + 类简单名映射（确定性、无状态）。

命名空间只换包前缀时，`core` / `nativehook` / `app/agent` 这些**子包段**和
`core/Albatross` 这些**类简单名**仍是稳定特征。这里两级都按命名空间派生：

  * 包段：保持包深度，每段 6 字符小写字母开头（`app/agent` -> `<seg>/<seg>`）；
  * 类简单名：10 字符、首字母大写、至少一个数字、不含 `$`/`_`；
  * 嵌套/合成后缀（`$Image`、`$$ExternalSyntheticLambda0`、d8 的 `-IA`）原样保留；
  * 编译器生成的 `R`/`BuildConfig` 只映射所在包，basename 不变；
  * **canonical 命名空间是恒等映射**：开发/回归路径（`qing.albatross`）字节级不变。

输入是 **canonical** 形态（包路径如 `app/agent`，类名如
`qing.albatross.core.Albatross$Image`）。映射只依赖
`(CLASS_MAP_VERSION, namespace, canonical 包/类名)`，所以两个独立构建的 dex
（`app_agent.dex` / `system_server.dex`）以及主机侧按次改写（B 档）能得到同一份
结果，不需要任何持久化状态。代价是知道 namespace 的人可以按公开算法枚举出映射


构建期改名工具里有同算法的独立实现
（这两个脚本不依赖 binding 包）；`test/apply_namespace_script_test.sh` 与
`test/dex_namespace_rebuild_test.sh` 会做一致性校验。
"""
from __future__ import annotations

import hashlib

# 算法/派生规则变化必须 bump：dex 命名空间缓存 schema 与 CLI 输出都会带上它。
# 子版本分开：类名映射保持 v1（同一 namespace 的类名不随包映射改变），包段映射
# 单独版本化。
CLASS_MAP_VERSION = 2
_CLASS_NAME_MAP_VERSION = 1
_PACKAGE_MAP_VERSION = 1

DEFAULT_NAMESPACE = 'qing.albatross'

# 框架类的包根（相对 canonical 命名空间的第一段）。重写时用它判定"这是框架类"：
# `android`/`service` 不在插件源码的 FRAMEWORK_SUBPACKAGES 里，但确实由框架 dex
# 定义；`demo`/`manager`/`inject_demo` 是目标 app 身份，绝不在这里。
FRAMEWORK_SUBPACKAGES = (
  'annotation', 'agent', 'app', 'binder', 'classloader', 'common', 'core',
  'exception', 'nativehook', 'plugin', 'reflection', 'search', 'server',
  'system_server', 'tracker', 'android', 'service', 'ocean',
)

# 映射名固定 10 字符：首字母大写 + 9 位小写字母/数字。固定长度让 native 的定长
# 缓冲（`albatross_class_name[64]` / `system_init_class[80]`）只需要按命名空间
# 长度校验，也天然避开 `java.lang` 里的短类名（String/Object/Class/...）。
_NAME_LEN = 10
_ALNUM = 'abcdefghijklmnopqrstuvwxyz0123456789'
_DIGITS = '0123456789'

# 包段固定 6 字符、小写字母开头（Java 包命名习惯）；深度与原包一致。
_PACKAGE_SEGMENT_LEN = 6
# 不能生成的包段：保留根、未参与映射的 app/工具包段、Java 关键字/受限标识符。
# 映射后的包段与 `<ns>.demo` / `<ns>.manager` 等并存，撞名会把两层包混在一起。
_RESERVED_PACKAGE_SEGMENTS = frozenset({
  'java', 'javax', 'android', 'dalvik', 'kotlin', 'kotlinx', 'com', 'org', 'net',
  'demo', 'manager', 'inject_demo', 'app', 'app32', 'albatross', 'albatrossdemo',
  # canonical 框架包段（含多段包的每一段）：映射后的 6 字符段不得与它们同名，
  # 否则 --check 的"canonical 子包目录残留"判定会误报，结构上也容易混淆。
  'annotation', 'agent', 'app', 'binder', 'classloader', 'common', 'core',
  'exception', 'nativehook', 'plugin', 'reflection', 'search', 'server',
  'system_server', 'tracker', 'service', 'ocean', 'system', 'hook', 'client',
  'thread',
  # Java keywords / restricted identifiers (package segments are lowercase)
  'abstract', 'assert', 'boolean', 'break', 'byte', 'case', 'catch', 'char',
  'class', 'const', 'continue', 'default', 'do', 'double', 'else', 'enum',
  'extends', 'final', 'finally', 'float', 'for', 'goto', 'if', 'implements',
  'import', 'instanceof', 'int', 'interface', 'long', 'native', 'new', 'package',
  'private', 'protected', 'public', 'return', 'short', 'static', 'strictfp',
  'super', 'switch', 'synchronized', 'this', 'throw', 'throws', 'transient',
  'try', 'void', 'volatile', 'while', 'true', 'false', 'null', 'var', 'record',
  'sealed', 'permits', 'yield',
})


class ClassMapError(ValueError):
  """映射冲突/非法输入。"""


def normalize_namespace(namespace) -> str:
  return str(namespace or '').strip().strip('.')


def is_canonical(namespace) -> bool:
  return normalize_namespace(namespace) == DEFAULT_NAMESPACE


def _derive(namespace: str, canonical_fqcn: str) -> str:
  """由 (namespace, canonical 类名) 派生简单名。"""
  digest = hashlib.sha256(
    b'albatross-class-map-v' + str(_CLASS_NAME_MAP_VERSION).encode('ascii')
    + b'\x00' + namespace.encode('utf-8')
    + b'\x00' + canonical_fqcn.encode('utf-8')).digest()
  chars = [chr(ord('A') + digest[0] % 26)]
  for i in range(1, _NAME_LEN):
    chars.append(_ALNUM[digest[i] % len(_ALNUM)])
  if not any(c in _DIGITS for c in chars):
    chars[-1] = _DIGITS[digest[_NAME_LEN - 1] % len(_DIGITS)]
  return ''.join(chars)


def _derive_package_segment(namespace: str, canonical_package: str, index: int) -> str:
  """由 (namespace, canonical 完整包路径, 段序号) 派生一个 6 字符小写包段。"""
  for attempt in range(256):
    digest = hashlib.sha256(
      b'albatross-package-map-v' + str(_PACKAGE_MAP_VERSION).encode('ascii')
      + b'\x00' + namespace.encode('utf-8')
      + b'\x00' + canonical_package.encode('utf-8')
      + b'\x00' + str(index).encode('ascii')
      + b'\x00' + str(attempt).encode('ascii')).digest()
    chars = [chr(ord('a') + digest[0] % 26)]
    for i in range(1, _PACKAGE_SEGMENT_LEN):
      chars.append(_ALNUM[digest[i] % len(_ALNUM)])
    segment = ''.join(chars)
    if segment not in _RESERVED_PACKAGE_SEGMENTS:
      return segment
  raise ClassMapError(
    f'cannot derive a legal package segment for {canonical_package!r} in {namespace!r}')


def _normalize_relative(text) -> str:
  """相对路径统一成 slash 形式（点号包路径/多余分隔符都归一）。

  调用方经常从 Java 包名（`app.agent`）或 FQCN（`app.agent.Foo`）直接传进来；
  包段哈希按 slash 分段计算，不归一会把 `app.agent` 当成单个段，产出的映射与
  dex 重写/A 档目录不一致（v2 踩过：插件 own 包变成一段）。
  """
  value = str(text or '').strip().lstrip('/').replace('.', '/')
  return '/'.join(part for part in value.split('/') if part)


def map_package(namespace, canonical_package: str) -> str:
  """canonical 相对包路径（slash 形式，如 `app/agent`）-> 映射后的包路径。

  canonical 恒等；空包（类直接位于命名空间下）返回空串；包深度保持不变。
  点号形态（`app.agent`）也接受，内部统一归一成 slash。
  """
  text = _normalize_relative(canonical_package)
  ns = normalize_namespace(namespace)
  if ns == DEFAULT_NAMESPACE or not text:
    return text
  segments = text.split('/')
  return '/'.join(
    _derive_package_segment(ns, text, index) for index in range(len(segments)))


def _split_nested(canonical_fqcn: str):
  """`pkg.Outer$Inner` -> (pkg, Outer, '$Inner')；D8 的 `Foo-IA` 也按后缀保留。

  返回 (package, 外层简单名, 原样保留的后缀)。
  """
  base, sep, nested = canonical_fqcn.partition('$')
  cut = len(base)
  dash = base.find('-')
  if dash > 0:
    cut = dash
  package, dot, simple = base[:cut].rpartition('.')
  suffix = base[cut:] + ((sep + nested) if sep else '')
  return (package if dot else ''), simple, suffix


def _is_generated_basename(name: str) -> bool:
  return name.split('$', 1)[0] in ('R', 'BuildConfig')


def _map_basename(namespace: str, canonical_fqcn: str) -> str:
  """只映射类简单名（含 `$`/`-IA` 后缀），包不变。"""
  package, simple, suffix = _split_nested(canonical_fqcn)
  if not simple:
    return canonical_fqcn.rpartition('.')[2]
  if _is_generated_basename(simple):
    return simple + suffix
  mapped = _derive(namespace, canonical_fqcn[:len(canonical_fqcn) - len(suffix)])
  return mapped + suffix


def map_simple_relative(namespace, canonical_relative: str) -> str:
  """只映射相对路径里的类简单名；包路径原样。

  输入必须是 **canonical** 相对路径（类名的哈希输入是完整 canonical FQCN）。
  用于"包已按 canonical 形态给出、只想换类名"的场合。
  """
  text = _normalize_relative(canonical_relative)
  ns = normalize_namespace(namespace)
  if ns == DEFAULT_NAMESPACE or not text:
    return text
  package, sep, base = text.rpartition('/')
  if not sep:
    package, base = '', text
  if _is_generated_basename(base):
    return text
  canonical_fqcn = DEFAULT_NAMESPACE + '.' + text.replace('/', '.')
  mapped = _map_basename(ns, canonical_fqcn)
  return (package + '/' if package else '') + mapped


def map_relative(namespace, canonical_relative: str) -> str:
  """canonical 相对路径（`app/agent/AppInjectAgent`）-> 目标包+类名。

  包段与类简单名都映射；`R`/`BuildConfig` 只映射包、basename 不变。
  canonical 命名空间恒等。类名的哈希输入是完整 canonical FQCN
  （`qing.albatross.<relative>`），与其他入口保持一致。
  """
  text = _normalize_relative(canonical_relative)
  ns = normalize_namespace(namespace)
  if ns == DEFAULT_NAMESPACE or not text:
    return text
  package, sep, base = text.rpartition('/')
  if not sep:
    package, base = '', text
  mapped_package = map_package(ns, package) if package else ''
  if _is_generated_basename(base):
    mapped_base = base
  else:
    canonical_fqcn = DEFAULT_NAMESPACE + '.' + text.replace('/', '.')
    mapped_base = _map_basename(ns, canonical_fqcn)
  return (mapped_package + '/' if mapped_package else '') + mapped_base


def map_fqcn(namespace, canonical_fqcn: str) -> str:
  """canonical 点号类名 -> 目标命名空间下的点号类名，**保留原包**。

  给任意包（外部插件）的 own 类用：包是作者身份，只换简单名。
  """
  canonical_fqcn = str(canonical_fqcn)
  if not canonical_fqcn:
    return canonical_fqcn
  ns = normalize_namespace(namespace)
  if ns == DEFAULT_NAMESPACE:
    return canonical_fqcn
  package, simple, _suffix = _split_nested(canonical_fqcn)
  if not simple:
    return canonical_fqcn
  mapped = _map_basename(ns, canonical_fqcn)
  return (package + '.' if package else '') + mapped


def map_framework_fqcn(namespace, canonical_fqcn: str) -> str:
  """canonical 点号类名 -> 目标命名空间下的点号类名（包段 + 简单名都映射）。

    canonical 命名空间下的类走包映射；不在 canonical 命名空间下的（外部插件）保持
    包、只换简单名（与 `map_fqcn` 一致）。
  """
  text = str(canonical_fqcn)
  if not text:
    return text
  ns = normalize_namespace(namespace)
  if ns == DEFAULT_NAMESPACE:
    return text
  prefix = DEFAULT_NAMESPACE + '.'
  if text.startswith(prefix):
    relative = text[len(prefix):].replace('.', '/')
    return ns + '.' + map_relative(ns, relative).replace('/', '.')
  return map_fqcn(ns, text)


def map_simple(namespace, canonical_simple: str) -> str:
  """只映射一个简单名（调用方已确定包/嵌套后缀）。"""
  ns = normalize_namespace(namespace)
  if ns == DEFAULT_NAMESPACE or not canonical_simple:
    return canonical_simple
  return _derive(ns, canonical_simple)


def is_generated_relative(relative: str) -> bool:
  """编译器生成的 `R` / `BuildConfig`（简单名是固定基础设施名，不算类名特征）。

  它们由 AGP 按包名生成、源码里没有声明；按"固定 basename"排除类清单/反推，
  但所在**包**仍随框架包映射（A/B 两端一致）。
  """
  base = str(relative or '').lstrip('/').rsplit('/', 1)[-1].split('$', 1)[0]
  return base in ('R', 'BuildConfig')


def is_framework_relative(relative: str) -> bool:
  """canonical 相对包路径是否属于框架类（结构化判定，见 FRAMEWORK_SUBPACKAGES）。"""
  text = str(relative or '').lstrip('/')
  head, sep, _ = text.partition('/')
  return bool(sep) and head in FRAMEWORK_SUBPACKAGES and not is_generated_relative(text)


def map_descriptor(namespace, canonical_descriptor: str, is_framework=None) -> str:
  """`Lqing/albatross/core/Foo$Inner;` -> `L<ns>/<mapped package>/<Mapped>$Inner;`。

    支持数组前缀（`[L...;`）；只处理 canonical 命名空间下、经 `is_framework`
    （默认结构化判定）确认为框架类的对象描述符，其它形态原样返回 —— 目标 app 的
    类名必须保持原值。
  """
  text = str(canonical_descriptor)
  ns = normalize_namespace(namespace)
  if ns == DEFAULT_NAMESPACE:
    return text
  mark = text.find('L')
  if mark < 0 or not text.endswith(';'):
    return text
  body = text[mark + 1:-1]
  prefix = DEFAULT_NAMESPACE.replace('.', '/') + '/'
  if not body.startswith(prefix):
    return text
  relative = body[len(prefix):]
  check = is_framework or is_framework_relative
  if not check(relative) and not is_generated_relative(relative):
    return text
  mapped = map_relative(ns, relative)
  return text[:mark + 1] + ns.replace('.', '/') + '/' + mapped + ';'


def canonical_fqcn(relative: str) -> str:
  """框架类相对包路径 -> canonical 点号类名。"""
  return DEFAULT_NAMESPACE + '.' + str(relative).replace('/', '.')


def canonical_descriptor(relative: str) -> str:
  return 'L' + DEFAULT_NAMESPACE.replace('.', '/') + '/' + str(relative).lstrip('/') + ';'


def relative_from_fqcn(fqcn: str, namespace=DEFAULT_NAMESPACE):
  """点号类名 -> 相对包路径；不在该命名空间下返回 None。"""
  prefix = normalize_namespace(namespace) + '.'
  text = str(fqcn)
  if not text.startswith(prefix):
    return None
  return text[len(prefix):].replace('.', '/')


def map_framework_fqcn_set(namespace, canonical_fqcns) -> dict:
  """批量映射（包+类）并做冲突检测；返回 {canonical: mapped}。"""
  ns = normalize_namespace(namespace)
  result = {}
  owners = {}
  for canonical in canonical_fqcns:
    mapped = map_framework_fqcn(ns, canonical)
    result[canonical] = mapped
    if mapped == canonical:
      continue
    # 嵌套/合成类跟着外层走；外层唯一就足以保证整族唯一。
    if '$' in canonical:
      continue
    other = owners.get(mapped)
    if other is not None and other != canonical:
      raise ClassMapError(
        f'class map collision in namespace {ns!r}: {other!r} and {canonical!r} '
        f'both map to {mapped!r}; use a different namespace')
    owners[mapped] = canonical
  return result


def map_fqcn_set(namespace, canonical_fqcns) -> dict:
  """同包内简单名映射并做冲突检测（包不变的 own/外部类用）。"""
  ns = normalize_namespace(namespace)
  result = {}
  owners = {}
  for canonical in canonical_fqcns:
    mapped = map_fqcn(ns, canonical)
    result[canonical] = mapped
    if mapped == canonical or '$' in canonical:
      continue
    other = owners.get(mapped)
    if other is not None and other != canonical:
      raise ClassMapError(
        f'class map collision in namespace {ns!r}: {other!r} and {canonical!r} '
        f'both map to {mapped!r}; use a different namespace')
    owners[mapped] = canonical
  return result


def inverse_map(namespace, canonical_fqcns=None) -> dict:
  """mapped 点号类名 -> canonical 点号类名（反推/CLI 用，框架包+类）。"""
  ns = normalize_namespace(namespace)
  names = canonical_fqcns if canonical_fqcns is not None else FRAMEWORK_CLASSES
  if ns == DEFAULT_NAMESPACE:
    return {name: name for name in names}
  return {mapped: canonical
          for canonical, mapped in map_framework_fqcn_set(ns, names).items()}


# canonical 框架类清单（相对包路径，如 `core/Albatross`）。由
# `binding/albatross-server/script/sync_framework_classes.py` 从 resource 的
# agent dex/jar 生成；只用于反推/CLI，不参与重写判定（重写按结构化子包规则），
# 因此清单过期不会造成静默错映射，host 测试会对 resource 做一致性校验。
# `FRAMEWORK_PACKAGES` 是清单里出现的全部**包路径**（含只有 R/BuildConfig 的包），
# 用于包段反推/检测。
try:
  from .framework_classes import FRAMEWORK_CLASSES, FRAMEWORK_PACKAGES  # noqa: F401
except ImportError:  # 直接按文件加载（镜像测试）时没有包上下文
  FRAMEWORK_CLASSES = ()
  FRAMEWORK_PACKAGES = ()


def framework_classes() -> tuple:
  return FRAMEWORK_CLASSES


def framework_packages() -> tuple:
  return FRAMEWORK_PACKAGES
