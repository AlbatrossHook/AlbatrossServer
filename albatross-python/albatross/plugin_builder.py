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
"""Compile a Java Albatross plugin to a bare dex with javac + d8.

The classpath is built from ``<resource>/jar/albatross.jar`` when present
(all plugin compileOnly dependencies merged into one jar).  Older resource
packages with only AARs still work: annotation/core/ocean/server AARs are
extracted automatically.  If the plugin base class
``qing.albatross.agent.AlbatrossPlugin`` is missing from both, the builder can
compile support classes from the framework source (``albatross-java/...``) or
use a prebuilt classes jar passed through ``--classpath``.
"""
from __future__ import annotations

import dataclasses
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import warnings
import zipfile
from pathlib import Path

from .exceptions import PluginBuildError
from . import class_map

DEFAULT_NAMESPACE = 'qing.albatross'
SUPPORT_CLASS = 'qing/albatross/agent/AlbatrossPlugin.class'
ALBATROSS_PLUGIN_SUPER = 'qing/albatross/agent/AlbatrossPlugin'


def active_namespace() -> str:
  """当前资源/配置使用的 Java 包命名空间。

  发布构建会把包前缀整体随机化（构建期整树改名），此时 resource 里的
  AAR/albatross.jar 已经是改名后的类。优先 ALBATROSS_NAMESPACE（发布脚本用），
  其次 Configuration.namespace（TOML 配置），最后 canonical。"""
  env = os.environ.get('ALBATROSS_NAMESPACE')
  if env:
    return env.strip().strip('.')
  try:
    from .common import Configuration
    return Configuration.namespace
  except Exception:
    return DEFAULT_NAMESPACE


def support_class(namespace: str | None = None) -> str:
  ns = (namespace or active_namespace())
  relative = (class_map.map_relative(ns, 'agent/AlbatrossPlugin')
              if not class_map.is_canonical(ns) else 'agent/AlbatrossPlugin')
  return ns.replace('.', '/') + '/' + relative + '.class'


def plugin_super(namespace: str | None = None) -> str:
  ns = (namespace or active_namespace())
  relative = (class_map.map_relative(ns, 'agent/AlbatrossPlugin')
              if not class_map.is_canonical(ns) else 'agent/AlbatrossPlugin')
  return ns.replace('.', '/') + '/' + relative


# 插件源码里真正属于"框架 API"的子包。只有这些前缀跟着命名空间走：插件常把目标
# app 的类名写成字符串（@TargetClass(className="qing.albatross.demo.X")、
# 广播 action、进程名 qing.albatross.inject_demo 等），那些是 **目标 app 的身份**，
# 不能被改名，否则 hook 会指向不存在的类。以 `class_map.FRAMEWORK_SUBPACKAGES`
# 为唯一真源，避免 A 档/插件工具链两套清单漂移（v2 漏过 android/service/ocean/
# system_server，导致这些框架 API 的 import 改了、简单名没改）。
FRAMEWORK_SUBPACKAGES = class_map.FRAMEWORK_SUBPACKAGES
_SUB_RE = '|'.join(FRAMEWORK_SUBPACKAGES)
_MIXED_NS_RE = re.compile(r'qing\.albatross/(?:' + _SUB_RE + r')(?=[/;])')
_SLASH_NS_RE = re.compile(r'qing/albatross/(?:' + _SUB_RE + r')(?=[/;])')
_UNDERSCORE_NS_RE = re.compile(r'qing_albatross_(?:' + _SUB_RE + r')(?=[_])')
_DOTTED_NS_RE = re.compile(r'qing\.albatross\.(?:' + _SUB_RE + r')\b')


_PLUGIN_PACKAGE_RE = re.compile(r'^\s*package\s+([A-Za-z0-9_.]+)\s*;', re.MULTILINE)
_PLUGIN_IMPORT_RE = re.compile(
  r'^\s*import\s+(?:static\s+)?([A-Za-z0-9_.*]+)\s*;', re.MULTILINE)
_PLUGIN_TYPE_RE = re.compile(
  r'^(?:public\s+|protected\s+|private\s+|abstract\s+|final\s+|sealed\s+|'
  r'non-sealed\s+|static\s+)*(@?interface|class|enum|record)\s+(\w+)', re.MULTILINE)
_PLUGIN_ANY_TYPE_RE = re.compile(
  r'^[ \t]*(?:public\s+|protected\s+|private\s+|abstract\s+|final\s+|sealed\s+|'
  r'non-sealed\s+|static\s+)*(@?interface|class|enum|record)\s+(\w+)', re.MULTILINE)


def plugin_source_identities(plugin_sources, namespace):
  """插件自己的包/类身份（canonical 源）-> (package_map, fqcn_map, package_classes)。

  plugin_sources 只包含插件作者源码（不含量并入的 gradle 依赖）；canonical 命名空间
  下的包段/类名都映射，外部包只换类名。
  """
  package_classes = {}
  identities = {}
  for path in plugin_sources:
    path = Path(path)
    try:
      text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
      continue
    match = _PLUGIN_PACKAGE_RE.search(text)
    package = match.group(1) if match else ''
    names = []
    if path.stem not in ('package-info', 'module-info'):
      names.append(path.stem)
    for type_match in _PLUGIN_TYPE_RE.finditer(text):
      if type_match.group(2) not in names:
        names.append(type_match.group(2))
    package_classes.setdefault(package, set()).update(names)
    for simple in names:
      identities[(package, simple)] = (package + '.' if package else '') + simple
  package_map = {}
  for package in package_classes:
    if package == DEFAULT_NAMESPACE or package.startswith(DEFAULT_NAMESPACE + '.'):
      relative = package[len(DEFAULT_NAMESPACE) + 1:] if package != DEFAULT_NAMESPACE else ''
      mapped = (namespace + (
        '.' + class_map.map_package(namespace, relative).replace('/', '.')
        if relative else ''))
      if mapped != package:
        package_map[package] = mapped
  fqcn_map = {}
  for (package, simple), canonical in identities.items():
    if package in package_map:
      relative = ((package[len(DEFAULT_NAMESPACE) + 1:] + '/')
                  if package != DEFAULT_NAMESPACE else '') + simple
      fqcn_map[canonical] = namespace + '.' + class_map.map_relative(
        namespace, relative).replace('/', '.')
    else:
      fqcn_map[canonical] = class_map.map_fqcn(namespace, canonical)
  return package_map, fqcn_map, {
    package: {simple: fqcn_map[canonical].rpartition('.')[2]
              for (pkg, simple), canonical in identities.items() if pkg == package}
    for package in package_classes}


def rewrite_plugin_source_text(text, namespace, package_map, fqcn_map,
                               package_classes) -> str:
  """插件作者源码：包声明/own 类名/包段都在编译前映射（随后再走框架改写）。"""
  if not package_map and not fqcn_map:
    return text
  package_match = _PLUGIN_PACKAGE_RE.search(text)
  package = package_match.group(1) if package_match else ''
  updated = text
  if package in package_map:
    updated = re.sub(
      r'(^\s*package\s+)' + re.escape(package) + r'(\s*;)',
      lambda match: match.group(1) + package_map[package] + match.group(2),
      updated, count=1, flags=re.MULTILINE)
  # 限定类名（own 类）
  if fqcn_map:
    keys = sorted(fqcn_map, key=len, reverse=True)
    fqcn_re = re.compile(
      r'(?<![A-Za-z0-9_$.])(?:' + '|'.join(re.escape(key) for key in keys)
      + r')(?![A-Za-z0-9_$])')
    updated = fqcn_re.sub(lambda match: fqcn_map[match.group(0)], updated)
  # 包路径（import/wildcard/限定引用）
  if package_map:
    pkg_keys = sorted(package_map, key=len, reverse=True)
    pkg_re = re.compile(
      r'(?<![A-Za-z0-9_$.])(?:' + '|'.join(re.escape(key) for key in pkg_keys)
      + r')(?![A-Za-z0-9_$])')
    updated = pkg_re.sub(lambda match: package_map[match.group(0)], updated)
  # 未限定简单名：同包 + import
  top_level_types = {match.group(2) for match in _PLUGIN_TYPE_RE.finditer(text)}
  any_types = {match.group(2) for match in _PLUGIN_ANY_TYPE_RE.finditer(text)}
  nested_types = any_types - top_level_types
  simple_map = {}
  for simple in package_classes.get(package, {}):
    simple_map[simple] = package_classes[package][simple]
  for match in _PLUGIN_IMPORT_RE.finditer(text):
    imported = match.group(1)
    if imported.endswith('.*'):
      imported = imported[:-2]
      for simple, mapped in package_classes.get(imported, {}).items():
        simple_map[simple] = mapped
      continue
    if imported in fqcn_map:
      simple_map[imported.rpartition('.')[2]] = fqcn_map[imported].rpartition('.')[2]
  for name in nested_types:
    simple_map.pop(name, None)
  primary = None
  if package_match is not None:
    for match in _PLUGIN_TYPE_RE.finditer(text):
      if match.group(2) in package_classes.get(package, {}):
        primary = match.group(2)
        break
  keys = sorted((key for key, value in simple_map.items() if key != value),
                key=len, reverse=True)
  if keys:
    simple_re = re.compile(
      r'(?<![.A-Za-z0-9_$])(?:' + '|'.join(re.escape(key) for key in keys)
      + r')(?![A-Za-z0-9_$])')
    parts = []
    for is_code, segment in _split_java_literals(updated):
      parts.append(simple_re.sub(lambda match: simple_map[match.group(0)], segment)
                   if is_code else segment)
    updated = ''.join(parts)
  return updated


def _split_java_literals(text: str):
  """近似 Java 词法：返回 [(is_code, segment)]（字符串/字符/注释原样保留）。"""
  segments = []
  i = 0
  n = len(text)
  start = 0

  def flush(end):
    if end > start:
      segments.append((True, text[start:end]))

  while i < n:
    ch = text[i]
    if ch == '/' and i + 1 < n and text[i + 1] == '/':
      flush(i)
      end = text.find('\n', i)
      end = n if end < 0 else end
      segments.append((False, text[i:end]))
      i = end
      start = i
      continue
    if ch == '/' and i + 1 < n and text[i + 1] == '*':
      flush(i)
      end = text.find('*/', i + 2)
      end = n if end < 0 else end + 2
      segments.append((False, text[i:end]))
      i = end
      start = i
      continue
    if ch in ('"', "'"):
      flush(i)
      quote = ch
      j = i + 1
      while j < n:
        if text[j] == '\\':
          j += 2
          continue
        if text[j] == quote:
          j += 1
          break
        if quote == '"' and text[j] == '\n':
          break
        j += 1
      segments.append((False, text[i:j]))
      i = j
      start = i
      continue
    i += 1
  flush(n)
  return segments


_FRAMEWORK_IMPORT_RE = re.compile(
  r'^([ \t]*import[ \t]+(static[ \t]+)?)([A-Za-z0-9_.*]+)([ \t]*;)', re.MULTILINE)


def _framework_import_index():
  """canonical 框架类（FQCN -> relative）与包（relative -> 直接类列表）。"""
  classes = {}
  packages = {}
  for relative in class_map.framework_classes():
    simple = relative.rsplit('/', 1)[-1]
    if '$' not in simple:
      classes[class_map.canonical_fqcn(relative)] = relative
      package = relative.rpartition('/')[0]
      if package:
        packages.setdefault(package, []).append(relative)
  return classes, packages


def _longest_framework_prefix(path: str, classes: dict):
  """`a.b.Outer.Inner` -> (Outer 的 relative, ['Inner'])；找不到返回 (None, parts)。"""
  parts = path.split('.')
  for index in range(len(parts), 0, -1):
    candidate = '.'.join(parts[:index])
    relative = classes.get(candidate)
    if relative is not None:
      return relative, parts[index:]
  return None, parts


def _mapped_framework_dotted(namespace: str, relative: str) -> str:
  return namespace + '.' + class_map.map_relative(namespace, relative).replace('/', '.')


def _rewrite_plugin_imports(text: str, namespace: str) -> str:
  """import 行单独处理：通配符包段、静态/嵌套 import 只映射类前缀。

  类简单名也映射，所以 `import pkg.*;` 必须把**包段**完整映射；`import
  pkg.Outer.Inner;` / `import static pkg.Class.MEMBER;` 只映射已知的框架类
  前缀，嵌套类型名/member 名保持原样。
  """
  classes, _packages = _framework_import_index()

  def replace(match):
    head, static, path, tail = (match.group(1), bool(match.group(2)),
                                match.group(3), match.group(4))
    if not path.startswith(DEFAULT_NAMESPACE + '.'):
      return match.group(0)
    wildcard = path.endswith('.*')
    base = path[:-2] if wildcard else path
    if wildcard and not static:
      relative_package = base[len(DEFAULT_NAMESPACE) + 1:].replace('.', '/')
      if relative_package.split('/', 1)[0] not in FRAMEWORK_SUBPACKAGES:
        return match.group(0)
      mapped = (namespace + '.' + class_map.map_package(
        namespace, relative_package).replace('/', '.'))
      return head + mapped + '.*' + tail
    relative, rest = _longest_framework_prefix(base, classes)
    if relative is None:
      return match.group(0)
    mapped = _mapped_framework_dotted(namespace, relative)
    if rest:
      mapped += '.' + '.'.join(rest)
    if wildcard:
      mapped += '.*'
    return head + mapped + tail

  return _FRAMEWORK_IMPORT_RE.sub(replace, text)


def _simple_name_map(original: str, namespace: str) -> dict:
  """未限定简单名 -> 映射名：只取顶层类 import 与通配符 import 的直接类。"""
  classes, packages = _framework_import_index()
  simple_map = {}
  ambiguous = set()

  def add(simple, mapped):
    if '$' in simple or simple == mapped:
      return
    existing = simple_map.get(simple)
    if existing is not None and existing != mapped:
      ambiguous.add(simple)
      return
    simple_map[simple] = mapped

  for match in _FRAMEWORK_IMPORT_RE.finditer(original):
    static = bool(match.group(2))
    path = match.group(3)
    if not path.startswith(DEFAULT_NAMESPACE + '.'):
      continue
    wildcard = path.endswith('.*')
    if wildcard and not static:
      relative_package = path[:-2][len(DEFAULT_NAMESPACE) + 1:].replace('.', '/')
      if relative_package.split('/', 1)[0] not in FRAMEWORK_SUBPACKAGES:
        continue
      for relative in packages.get(relative_package, ()):
        simple = relative.rsplit('/', 1)[-1]
        add(simple, class_map.map_relative(namespace, relative).rsplit('/', 1)[-1])
      continue
    if static:
      # `import static Class.MEMBER` 的 member 不是类名；嵌套类型同理。
      continue
    relative, rest = _longest_framework_prefix(path, classes)
    if relative is None or rest:
      continue
    simple = relative.rsplit('/', 1)[-1]
    add(simple, class_map.map_relative(namespace, relative).rsplit('/', 1)[-1])

  for simple in ambiguous:
    simple_map.pop(simple, None)
  return simple_map


def _replace_simple_names_in_code(text: str, simple_map: dict) -> str:
  """只替换代码段：字符串/注释里与类同名的文案（如 log tag "Albatross"）不动。"""
  if not simple_map:
    return text
  keys = sorted(simple_map, key=len, reverse=True)
  pattern = re.compile(
    r'(?<![A-Za-z0-9_$])(' + '|'.join(re.escape(key) for key in keys)
    + r')(?![A-Za-z0-9_$])')
  segments = []
  for is_code, segment in _split_java_literals(text):
    if is_code:
      segment = pattern.sub(lambda match: simple_map[match.group(1)], segment)
    segments.append(segment)
  return ''.join(segments)


def rewrite_namespace_source(text: str, namespace: str) -> str:
  """插件源码里引用框架 API 的 canonical 前缀/类名换成目标命名空间。

  插件作者始终按 canonical API 写，发布构建/运行时命名空间由构建参数决定。
  与构建期的"整棵树改名"不同：这里只改框架子包（见
  FRAMEWORK_SUBPACKAGES），目标 app 自己的类名（含 qing.albatross.demo.*、
  qing.albatross.inject_demo 这类）保持不变。

  类简单名也按命名空间映射（`class_map`）：import 行先单独处理（通配符包段/
  静态/嵌套 import），再替换限定形态（import/限定引用/`@TargetClass` 里的
  FQCN/描述符），最后按 import 表替换**代码段里**的未限定简单名。
  """
  if not namespace or namespace == DEFAULT_NAMESPACE:
    return text
  original = text
  ns_slash = namespace.replace('.', '/')
  ns_underscore = namespace.replace('_', '_1').replace('.', '_')
  # 0) import 行：通配符 import 的包段要逐段映射；静态/嵌套 import 只换类前缀
  #    （member/嵌套类型名不是类简单名，不能按类名再哈希一次）。
  text = _rewrite_plugin_imports(text, namespace)
  # 1) 限定形态：canonical framework 类名 -> <ns>/<mapped>
  for relative in class_map.framework_classes():
    canonical_dotted = class_map.canonical_fqcn(relative)
    mapped_dotted = _mapped_framework_dotted(namespace, relative)
    text = re.sub(r'(?<![A-Za-z0-9_$.])' + re.escape(canonical_dotted)
                  + r'(?![A-Za-z0-9_$])', mapped_dotted, text)
    canonical_slash = 'qing/albatross/' + relative
    mapped_slash = ns_slash + '/' + class_map.map_relative(namespace, relative)
    text = re.sub(r'L' + re.escape(canonical_slash) + r';',
                  'L' + mapped_slash + ';', text)
    text = re.sub(r'(?<![A-Za-z0-9_$/])' + re.escape(canonical_slash)
                  + r'(?=[/;])', mapped_slash, text)
    canonical_mixed = 'qing.albatross/' + relative
    mapped_mixed = ns_slash + '/' + class_map.map_relative(namespace, relative)
    text = re.sub(r'(?<![A-Za-z0-9_$.])' + re.escape(canonical_mixed)
                  + r'(?![A-Za-z0-9_$/])', mapped_mixed, text)
  # 2) 剩余 token（进程名/action 等非类名形态）只换前缀
  ns_slash_plain = ns_slash
  text = _MIXED_NS_RE.sub(lambda m: ns_slash_plain + m.group(0)[len(DEFAULT_NAMESPACE):], text)
  text = _SLASH_NS_RE.sub(lambda m: ns_slash_plain + m.group(0)[len('qing/albatross'):], text)
  text = _UNDERSCORE_NS_RE.sub(
      lambda m: ns_underscore + m.group(0)[len('qing_albatross'):], text)
  text = _DOTTED_NS_RE.sub(lambda m: namespace + m.group(0)[len(DEFAULT_NAMESPACE):], text)
  # 3) 未限定简单名：只改代码段（字符串/注释里的同名文案不动）。
  return _replace_simple_names_in_code(text, _simple_name_map(original, namespace))


PLUGIN_SIDECAR_SUFFIX = '.json'
DEFAULT_MIN_API = 26
DEFAULT_JAVA_VERSION = 8
SUPPORT_JAVA_VERSION = 8
SUPPORT_JAVA_FALLBACK = 17
SUPPORT_HINT = (
  'the plugin base class qing.albatross.agent.AlbatrossPlugin is not in the resource AARs: '
  'pass --framework-source <albatross-java/agent_lib_common/src/main/java> or '
  '--classpath <agent-classes.jar>'
)
JAVA_SOURCE_EXCLUDES = {'build', '.git', '.gradle', '.idea', '.cxx', 'captures', '.kotlin'}
GRADLE_BUILD_FILES = ('build.gradle.kts', 'build.gradle')
GRADLE_SETTINGS_FILES = ('settings.gradle.kts', 'settings.gradle')
# Gradle configurations whose project(...) dependencies have to be compiled INTO the
# plugin dex: nothing provides those classes at runtime.
BUNDLED_PROJECT_CONFIGS = frozenset({'implementation', 'api', 'runtimeonly'})
# Configurations provided by the runtime (framework dex / host app): javac classpath only.
CLASSPATH_PROJECT_CONFIGS = frozenset({'compileonly', 'compileonlyapi', 'provided'})
GRADLE_VARIANT_PREFIXES = ('debug', 'release')
GRADLE_IGNORED_CONFIG_HINTS = ('test', 'kapt', 'ksp', 'annotationprocessor')
# ``compileOptions { sourceCompatibility ... }`` (kts and groovy forms).
_GRADLE_SOURCE_COMPAT_RE = re.compile(r'\bsourceCompatibility\s*(?:=\s*)?([^\n;{}]+)')
_GRADLE_CATALOG_REF_RE = re.compile(r'libs\.versions\.([A-Za-z_][\w]*)')
# javac's "  (use -source 16 or higher to enable ...)" hint.
_GRADLE_REQUIRED_SOURCE_RE = re.compile(r'use -source (\d+) or higher')
# ``flatDir { dirs(...) }`` dependency repositories (settings/root build files).
# ``dirs`` arguments may nest one call level: ``dirs("libs", file("more"))``.
_GRADLE_ASSIGNMENT_RE = re.compile(r'(?m)^\s*(?:val|var|def)\s+([A-Za-z_]\w*)\s*=\s*(.+)$')
_GRADLE_FLATDIR_BLOCK_RE = re.compile(r'\bflatDir\s*\{([^{}]*)\}', re.S)
_GRADLE_FLATDIR_CALL_RE = re.compile(
  r'\bflatDir\s*\.\s*dirs?\s*\(((?:[^()]|\([^()]*\))*)\)')
_GRADLE_DIRS_CALL_RE = re.compile(r'\bdirs?\s*\(((?:[^()]|\([^()]*\))*)\)')
_GRADLE_DIRS_BARE_RE = re.compile(r'\bdirs?\s+([\'"][^\'"]+[\'"]|[A-Za-z_]\w*)')


@dataclasses.dataclass(frozen=True)
class Toolchain:
  javac: str
  d8: str
  android_jar: str
  android_sdk: str | None = None
  java_home: str | None = None
  build_tools: str | None = None

  def to_dict(self) -> dict:
    return {
      'javac': self.javac,
      'd8': self.d8,
      'android_jar': self.android_jar,
      'android_sdk': self.android_sdk,
      'java_home': self.java_home,
      'build_tools': self.build_tools,
    }


@dataclasses.dataclass
class BuildOptions:
  source: str
  output: str | None = None
  classpath: tuple[str, ...] = ()
  resource_dir: str | None = None
  use_resource_jars: bool = True
  framework_sources: tuple[str, ...] = ()
  min_api: int = DEFAULT_MIN_API
  debug: bool = False
  java_version: int = DEFAULT_JAVA_VERSION
  keep_intermediate: bool = False
  dry_run: bool = False
  javac: str | None = None
  d8: str | None = None
  android_jar: str | None = None
  android_sdk: str | None = None
  android_platform: str | None = None
  build_tools: str | None = None
  java_home: str | None = None
  cwd: str | None = None
  environ: dict | None = dataclasses.field(default=None, repr=False)
  write_metadata: bool = True
  require_plugin_class: bool = False
  plugin_class: str | None = None
  use_gradle_deps: bool = True
  gradle_settings: str | None = None
  # 目标框架命名空间（None = 读 Configuration.namespace / canonical）。发布构建把
  # qing.albatross 整体换名后，插件源码仍按 canonical 写，编译前由这里改写。
  namespace: str | None = None


@dataclasses.dataclass
class BuildResult:
  output: str
  source: str
  classes: int
  size: int
  dry_run: bool
  tools: dict
  classpath: tuple[str, ...] = ()
  support_sources: tuple[str, ...] = ()
  commands: tuple[tuple[str, ...], ...] = ()
  work_dir: str | None = None
  plugin_classes: tuple[str, ...] = ()
  plugin_class: str | None = None
  plugin_class_source: str | None = None
  manifest_plugin_class: str | None = None
  sidecar: str | None = None
  gradle_deps: dict = dataclasses.field(default_factory=dict)
  manifest_metadata: dict = dataclasses.field(default_factory=dict)

  def to_dict(self) -> dict:
    return {
      'output': self.output,
      'source': self.source,
      'classes': self.classes,
      'size': self.size,
      'dry_run': self.dry_run,
      'tools': self.tools,
      'classpath': list(self.classpath),
      'support_sources': list(self.support_sources),
      'commands': [list(command) for command in self.commands],
      'work_dir': self.work_dir,
      'plugin_classes': list(self.plugin_classes),
      'plugin_class': self.plugin_class,
      'plugin_class_source': self.plugin_class_source,
      'manifest_plugin_class': self.manifest_plugin_class,
      'sidecar': self.sidecar,
      'gradle': self.gradle_deps,
      'manifest': self.manifest_metadata,
    }


def _env(options: BuildOptions) -> dict:
  return dict(options.environ if options.environ is not None else os.environ)


def _cwd(options: BuildOptions) -> Path:
  return Path(options.cwd or os.getcwd()).resolve()


def _version_key(name: str) -> tuple[int, int, int]:
  match = re.search(r'(\d+)(?:\.(\d+))?(?:\.(\d+))?', name)
  if not match:
    return (0, 0, 0)
  return tuple(int(part or 0) for part in match.groups())


def _first_existing(candidates) -> str | None:
  for candidate in candidates:
    if not candidate:
      continue
    path = Path(str(candidate)).expanduser()
    if path.is_file():
      return str(path.resolve())
  return None


def _which(name: str, environ: dict) -> str | None:
  return shutil.which(name, path=environ.get('PATH'))


def find_java_home(javac: str | None, explicit_home: str | None = None, environ=None) -> str | None:
  environ = os.environ if environ is None else environ
  if explicit_home and (Path(explicit_home) / 'bin').is_dir():
    return str(Path(explicit_home).expanduser().resolve())
  if javac:
    path = Path(javac).resolve()
    if path.parent.name == 'bin':
      return str(path.parent.parent)
  home = environ.get('JAVA_HOME')
  if home and (Path(home) / 'bin').is_dir():
    return str(Path(home).expanduser().resolve())
  return None


def find_javac(explicit: str | None = None, java_home: str | None = None, environ=None) -> str:
  environ = os.environ if environ is None else environ
  exe = 'javac.exe' if os.name == 'nt' else 'javac'
  candidates = [explicit]
  for home in (java_home, environ.get('JAVA_HOME')):
    if home:
      candidates.append(os.path.join(home, 'bin', exe))
  which = _which('javac', environ)
  if which:
    candidates.append(which)
  for pattern in (
    '/usr/lib/jvm/*/bin/javac',
    os.path.expanduser('~/.sdkman/candidates/java/*/bin/javac'),
    os.path.expanduser('~/android-studio*/jbr/bin/javac'),
    '/opt/android-studio*/jbr/bin/javac',
    os.path.expanduser('~/jdk*/bin/javac'),
    '/opt/jdk*/bin/javac',
  ):
    candidates.extend(sorted(glob.glob(pattern), reverse=True))
  found = _first_existing(candidates)
  if found:
    return found
  raise PluginBuildError(
    'javac not found. Install a JDK (8+) and/or pass --javac / --java-home, '
    'or set JAVA_HOME.'
  )


def find_android_sdk(explicit: str | None = None, environ=None, cwd: Path | None = None) -> str | None:
  environ = os.environ if environ is None else environ
  cwd = cwd or Path.cwd()
  candidates = []
  if explicit:
    candidates.append(explicit)
  for key in ('ANDROID_SDK_ROOT', 'ANDROID_HOME'):
    value = environ.get(key)
    if value:
      candidates.append(value)
  roots = [cwd, cwd / 'albatross-java', cwd / 'java' / 'albatross-android'] + list(cwd.parents)[:5]
  for root in roots:
    local_properties = root / 'local.properties'
    if not local_properties.is_file():
      continue
    try:
      text = local_properties.read_text(encoding='utf-8', errors='replace')
    except OSError:
      continue
    for line in text.splitlines():
      line = line.strip()
      if line.startswith('sdk.dir='):
        candidates.append(line.split('=', 1)[1].strip())
  candidates.extend([
    '~/Android/Sdk',
    '~/Library/Android/sdk',
    '~/android-sdk',
    '/opt/android-sdk',
    '/opt/android-sdk-*',
    '/usr/local/android-sdk',
  ])
  seen = set()
  for candidate in candidates:
    for expanded in glob.glob(os.path.expanduser(os.path.expandvars(str(candidate)))):
      path = Path(expanded)
      key = str(path.resolve()) if path.exists() else str(path)
      if key in seen:
        continue
      seen.add(key)
      if (path / 'platforms').is_dir() or (path / 'build-tools').is_dir():
        return str(path.resolve())
  return None


def find_android_jar(sdk: str | None, platform: str | None = None, explicit: str | None = None) -> str:
  if explicit:
    path = Path(explicit).expanduser()
    if not path.is_file():
      raise PluginBuildError(f'android.jar not found: {explicit}')
    return str(path.resolve())
  if not sdk:
    raise PluginBuildError(
      'Android SDK not found. Pass --android-sdk (or --android-jar), or set '
      'ANDROID_SDK_ROOT / ANDROID_HOME, or add sdk.dir to local.properties.'
    )
  platforms_dir = Path(sdk) / 'platforms'
  if platform:
    names = [platform] if platform.startswith('android-') else [f'android-{platform}']
    for name in names:
      candidate = platforms_dir / name / 'android.jar'
      if candidate.is_file():
        return str(candidate.resolve())
    raise PluginBuildError(f'android.jar not found for platform {platform!r} under {platforms_dir}')
  candidates = []
  if platforms_dir.is_dir():
    for child in platforms_dir.iterdir():
      jar = child / 'android.jar'
      if child.is_dir() and jar.is_file():
        candidates.append((_version_key(child.name), child.name, jar))
  if not candidates:
    raise PluginBuildError(f'no android.jar found under {platforms_dir}')
  candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
  return str(candidates[0][2].resolve())


def find_d8(sdk: str | None, build_tools: str | None = None, explicit: str | None = None, environ=None) -> str:
  environ = os.environ if environ is None else environ
  if explicit:
    path = Path(explicit).expanduser()
    if not path.is_file():
      raise PluginBuildError(f'd8 not found: {explicit}')
    return str(path.resolve())
  names = ('d8.bat', 'd8') if os.name == 'nt' else ('d8', 'd8.bat')
  dirs = []
  if sdk:
    tools_dir = Path(sdk) / 'build-tools'
    if build_tools:
      dirs = [tools_dir / build_tools]
    elif tools_dir.is_dir():
      dirs = sorted((child for child in tools_dir.iterdir() if child.is_dir()),
                    key=lambda child: _version_key(child.name), reverse=True)
  for directory in dirs:
    for name in names:
      candidate = directory / name
      if candidate.is_file():
        return str(candidate.resolve())
  which = _first_existing([_which('d8', environ)])
  if which:
    return which
  raise PluginBuildError(
    'd8 not found. Pass --d8 or --android-sdk/--build-tools pointing at an '
    'Android SDK build-tools directory that contains d8.'
  )


def resolve_toolchain(options: BuildOptions) -> Toolchain:
  environ = _env(options)
  javac = find_javac(options.javac, options.java_home, environ)
  java_home = find_java_home(javac, options.java_home, environ)
  sdk = find_android_sdk(options.android_sdk, environ, _cwd(options))
  android_jar = find_android_jar(sdk, options.android_platform, options.android_jar)
  d8 = find_d8(sdk, options.build_tools, options.d8, environ)
  return Toolchain(
    javac=javac,
    d8=d8,
    android_jar=android_jar,
    android_sdk=sdk,
    java_home=java_home,
    build_tools=options.build_tools,
  )


def split_classpath(values, base: Path | None = None) -> list[str]:
  base = base or Path.cwd()
  entries = []
  for value in values or ():
    if value is None:
      continue
    for part in str(value).split(os.pathsep):
      if not part:
        continue
      path = Path(part).expanduser()
      if not path.is_absolute():
        path = base / path
      path = str(path.resolve())
      if path not in entries:
        entries.append(path)
  return entries


def _extract_aar_classes(aar: Path, destination: Path, label: str) -> str | None:
  try:
    with zipfile.ZipFile(aar) as archive:
      if 'classes.jar' not in archive.namelist():
        warnings.warn(f'{label}: {aar} has no classes.jar', stacklevel=3)
        return None
      data = archive.read('classes.jar')
  except (OSError, zipfile.BadZipFile) as exc:
    warnings.warn(f'{label}: cannot read {aar}: {exc}', stacklevel=3)
    return None
  destination.parent.mkdir(parents=True, exist_ok=True)
  destination.write_bytes(data)
  return str(destination)


def expand_classpath(entries, work_dir: Path) -> list[str]:
  expanded = []
  for entry in entries:
    path = Path(entry)
    if path.is_dir():
      expanded.append(str(path))
      continue
    if not path.is_file():
      raise PluginBuildError(f'classpath entry not found: {entry}')
    if path.suffix.lower() == '.aar':
      extracted = _extract_aar_classes(path, work_dir / 'classpath-aar' / f'{path.stem}-classes.jar', 'classpath')
      if extracted:
        expanded.append(extracted)
    else:
      expanded.append(str(path))
  return expanded


def resource_classpath(resource_dir: str, work_dir: Path) -> list[str]:
  jar_dir = Path(resource_dir) / 'jar'
  if not jar_dir.is_dir():
    warnings.warn(f'resource has no jar/ directory: {jar_dir}', stacklevel=3)
    return []
  # Preferred layout: one compile-only jar with all plugin dependencies
  # (annotation/core/server/ocean + agent_lib_common/app_agent_lib).
  combined = jar_dir / 'albatross.jar'
  if combined.is_file():
    entries = [str(combined.resolve())]
    for jar in sorted(jar_dir.glob('*.jar')):
      if jar.name != combined.name:
        entries.append(str(jar.resolve()))
    return entries
  # Backward-compatible layout: individual AARs + jars.
  entries = []
  for aar in sorted(jar_dir.glob('*.aar')):
    extracted = _extract_aar_classes(aar, work_dir / 'resource-aar' / f'{aar.stem}-classes.jar', 'resource')
    if extracted:
      entries.append(extracted)
  for jar in sorted(jar_dir.glob('*.jar')):
    entries.append(str(jar.resolve()))
  return entries


def gradle_flat_classpath(gradle: 'GradleDeps', work_dir: Path) -> list[str]:
  """Classes from the project's own ``flatDir`` dependency repositories.

  ``AlbatrossServer`` satisfies ``compileOnly("qing.albatross:core-release:1.0@aar")``
  through ``flatDir { dirs(<root>/../resource/jar) }``; those AARs are the
  artifacts matching that tree's sources, so they must precede the CLI's
  bundled ``albatross.jar`` when a module is compiled from source.
  """
  entries: list[str] = []
  for directory in gradle.flat_dirs:
    base = Path(directory)
    if not base.is_dir():
      continue
    for jar in sorted(base.glob('*.jar')):
      path = str(jar.resolve())
      if path not in entries:
        entries.append(path)
    for aar in sorted(base.glob('*.aar')):
      extracted = _extract_aar_classes(
        aar, work_dir / 'flatdir-aar' / f'{aar.stem}-classes.jar', 'flatDir')
      if extracted and extracted not in entries:
        entries.append(extracted)
  return entries


def default_resource_dir() -> str | None:
  try:
    from .common import Configuration
    return Configuration.resource_dir
  except Exception as exc:
    warnings.warn(f'resource jars unavailable: {exc}', stacklevel=3)
    return None


def classpath_contains(entries, relative_class: str) -> bool:
  for entry in entries:
    path = Path(entry)
    if path.is_dir():
      if (path / relative_class).is_file():
        return True
      continue
    if not path.is_file():
      continue
    if path.suffix.lower() == '.aar':
      try:
        with zipfile.ZipFile(path) as archive:
          if 'classes.jar' not in archive.namelist():
            continue
          import io
          with zipfile.ZipFile(io.BytesIO(archive.read('classes.jar'))) as classes:
            if relative_class in classes.namelist():
              return True
      except (OSError, zipfile.BadZipFile):
        continue
      continue
    try:
      if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
          if relative_class in archive.namelist():
            return True
    except OSError:
      continue
  return False


def _framework_roots(cwd: Path, source: Path) -> list[Path]:
  bases = [cwd, source if source.is_dir() else source.parent]
  roots = []
  for base in bases:
    for parent in [base] + list(base.parents)[:6]:
      for relative in ('albatross-java/agent_lib_common/src/main/java',
                       'java/albatross-android/agent_lib_common/src/main/java',
                       'agent_lib_common/src/main/java'):
        candidate = parent / relative
        if candidate.is_dir() and candidate not in roots:
          roots.append(candidate)
  return roots


def _plugin_super_markers():
  """(命名空间路径, 基类文件名) 候选：映射后的基类 + canonical 兼容。"""
  namespace = active_namespace()
  ns_path = namespace.replace('.', '/')
  stem = plugin_super(namespace).rsplit('/', 1)[-1]
  markers = []
  for path in (ns_path, DEFAULT_NAMESPACE.replace('.', '/')):
    for name in (stem, 'AlbatrossPlugin'):
      markers.append((path, name + '.java'))
  return list(dict.fromkeys(markers))


def find_framework_sources(explicit_paths, cwd: Path, source: Path) -> tuple[list[Path], list[Path]]:
  files = []
  source_roots = []

  def add_file(path: Path):
    resolved = path.resolve()
    if resolved not in files:
      files.append(resolved)

  def add_root(path: Path):
    resolved = path.resolve()
    if resolved not in source_roots:
      source_roots.append(resolved)

  markers = _plugin_super_markers()
  marker_names = tuple(dict.fromkeys(name for _, name in markers))

  def find_marker(root: Path):
    for relative_path, name in markers:
      candidate = root
      for segment in relative_path.split('/'):
        candidate = candidate / segment
      candidate = candidate / name
      if candidate.is_file():
        return candidate
    return None

  for raw in explicit_paths or ():
    path = Path(raw).expanduser()
    if path.is_file():
      add_file(path)
      add_root(path.parent)
      continue
    if not path.is_dir():
      raise PluginBuildError(f'framework source not found: {raw}')
    marker = find_marker(path)
    if marker is not None:
      add_file(marker)
      add_root(path)
      continue
    matches = []
    for name in marker_names:
      matches.extend(sorted(path.rglob(name)))
    if matches:
      for match in matches:
        add_file(match)
      add_root(path)
      continue
    java_files = sorted(path.rglob('*.java'))
    if not java_files:
      raise PluginBuildError(f'no Java sources found under framework source: {raw}')
    for java_file in java_files:
      add_file(java_file)
    add_root(path)

  if not files:
    for root in _framework_roots(cwd, source):
      marker = find_marker(root)
      if marker is not None:
        add_file(marker)
        add_root(root)
        break
  return files, source_roots


def java_source_root(source: Path) -> Path:
  """Use src/main/java for Gradle-style trees so tests are not compiled."""
  if source.is_dir() and (source / 'src' / 'main' / 'java').is_dir():
    return source / 'src' / 'main' / 'java'
  return source


def collect_java_sources(source: Path) -> list[Path]:
  source = java_source_root(source)
  if source.is_file():
    if source.suffix.lower() != '.java':
      raise PluginBuildError(f'not a Java source file: {source}')
    return [source.resolve()]
  if source.is_dir():
    files = []
    for dirpath, dirnames, filenames in os.walk(source):
      dirnames[:] = [name for name in dirnames if name not in JAVA_SOURCE_EXCLUDES]
      for name in filenames:
        if name.endswith('.java'):
          files.append((Path(dirpath) / name).resolve())
    files.sort()
    if not files:
      raise PluginBuildError(f'no .java files under {source}')
    return files
  raise PluginBuildError(f'source not found: {source}')


def _skip_precheck_dir(dirpath, name: str) -> bool:
  """Directories whose Kotlin/AIDL cannot end up in the plugin dex."""
  if name in JAVA_SOURCE_EXCLUDES:
    return True
  # Gradle test source sets (``src/test*``/``src/androidTest*``) are not
  # compiled into the plugin; variant sets (``src/debug`` etc.) still are.
  parent = Path(dirpath).name
  return parent == 'src' and (name.startswith('test') or name.startswith('androidTest'))


def _iter_sources_with_suffix(root: Path, suffix: str):
  """Walk *root* skipping build dirs and test source sets (no test files)."""
  for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = sorted(name for name in dirnames if not _skip_precheck_dir(dirpath, name))
    for name in sorted(filenames):
      if name.endswith(suffix):
        yield Path(dirpath) / name


def _source_precheck(source: Path, sources) -> None:
  """Reject source trees that need Gradle/AAPT/AIDL support.

  Test source sets (``src/test*``/``src/androidTest*``) are skipped: they never
  end up in the plugin dex, so a Kotlin or AIDL unit test must not block
  building a plain Java plugin module.  Everything else that javac would see
  (``src/main`` and variant sets such as ``src/debug``) is still rejected.
  """
  root = source if source.is_dir() else source.parent
  for path in _iter_sources_with_suffix(root, '.kt'):
    raise PluginBuildError(
      f'Kotlin source is not supported by the source-dir builder: {path}; '
      'build the module with Gradle (or script/build_plugin_dex.py) first'
    )
  for path in _iter_sources_with_suffix(root, '.aidl'):
    raise PluginBuildError(
      f'AIDL is not supported by the source-dir builder: {path}; '
      'build the module with Gradle (or script/build_plugin_dex.py) first'
    )
  res_dir = root / 'src' / 'main' / 'res'
  if not res_dir.is_dir():
    res_dir = root / 'res'
  if not res_dir.is_dir():
    return
  for path in sources:
    try:
      text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
      continue
    if re.search(r'\bR\s*\.\s*[A-Za-z_]', text):
      raise PluginBuildError(
        f'{path} references generated R resources, but the source-dir builder does not '
        'run aapt2; build the module with Gradle (or script/build_plugin_dex.py) first'
      )


def _strip_gradle_comments(text: str) -> str:
  """Drop // and /* */ comments while leaving string literals intact."""
  out: list[str] = []
  index = 0
  length = len(text)
  quote = None
  while index < length:
    char = text[index]
    if quote is not None:
      out.append(char)
      if char == '\\' and index + 1 < length:
        out.append(text[index + 1])
        index += 2
        continue
      if char == quote:
        quote = None
      index += 1
      continue
    if char in ('"', "'"):
      quote = char
      out.append(char)
      index += 1
      continue
    if text.startswith('//', index):
      end = text.find('\n', index)
      if end < 0:
        break
      index = end
      continue
    if text.startswith('/*', index):
      end = text.find('*/', index + 2)
      index = length if end < 0 else end + 2
      continue
    out.append(char)
    index += 1
  return ''.join(out)


_PROJECT_DEP_RE = re.compile(
  r'(?P<config>[A-Za-z_][\w.]*)\s*(?:\(\s*)?project\s*\((?P<args>[^()]*)\)'
)
_GRADLE_PROJECT_DIR_RE = re.compile(
  r'\bproject\s*\(\s*(?:path\s*[=:]\s*)?["\']([^"\']+)["\']\s*\)\s*\.\s*projectDir\s*=\s*'
  r'(?:new\s+)?(?:File|file)\s*\(\s*["\']([^"\']+)["\']\s*\)'
)
# Android's versionName (any indentation) and a top-level project `version`
# (column 0 only: nested blocks also use `version "x"`, e.g. cmake.version).
_GRADLE_VERSION_NAME_RE = re.compile(r'(?m)^\s*versionName\s*[=:]?\s*["\']([^"\']+)["\']')
_GRADLE_PROJECT_VERSION_RE = re.compile(r'(?m)^version\s*[=:]?\s*["\']([^"\']+)["\']')
_SOURCE_CLASS_DECL_RE = re.compile(
  r'\b(?:public\s+|protected\s+|private\s+)?'
  r'(?:(?:abstract|final|static|sealed|non-sealed|strictfp)\s+)*'
  r'(?:class|interface|enum|record)\s+([A-Za-z_$][\w$]*)'
)


@dataclasses.dataclass(frozen=True)
class GradleProjectDependency:
  configuration: str
  project: str
  kind: str  # 'bundled' (goes into the dex) or 'classpath' (compile only)


def _normalize_project_path(value: str) -> str:
  path = value.strip()
  if not path:
    return ':'
  if not path.startswith(':'):
    path = ':' + path
  return path.rstrip(':') or ':'


def _project_dependency_kind(configuration: str) -> str | None:
  name = configuration.strip().lower()
  if not name or any(hint in name for hint in GRADLE_IGNORED_CONFIG_HINTS):
    return None
  for prefix in GRADLE_VARIANT_PREFIXES:
    stripped = name[len(prefix):]
    if name.startswith(prefix) and (
        stripped in BUNDLED_PROJECT_CONFIGS or stripped in CLASSPATH_PROJECT_CONFIGS):
      name = stripped
      break
  if name in BUNDLED_PROJECT_CONFIGS:
    return 'bundled'
  if name in CLASSPATH_PROJECT_CONFIGS:
    return 'classpath'
  return None


def _project_target_from_args(args: str) -> str | None:
  values = re.findall(r'["\']([^"\']+)["\']', args)
  if not values:
    return None
  for value in values:
    if value.strip().startswith(':'):
      return value.strip()
  return values[-1].strip()


def parse_gradle_project_dependencies(text: str) -> tuple[GradleProjectDependency, ...]:
  """Extract ``project(':name')`` dependencies from a build.gradle(.kts)."""
  clean = _strip_gradle_comments(text)
  found: dict[str, GradleProjectDependency] = {}
  for match in _PROJECT_DEP_RE.finditer(clean):
    configuration = match.group('config')
    kind = _project_dependency_kind(configuration)
    if kind is None:
      continue
    target = _project_target_from_args(match.group('args'))
    if not target:
      continue
    project = _normalize_project_path(target)
    if project == ':':
      continue
    existing = found.get(project)
    if existing is not None and existing.kind == 'bundled':
      continue
    found[project] = GradleProjectDependency(configuration, project, kind)
  return tuple(found.values())


def parse_gradle_settings(text: str, root: Path) -> dict[str, Path]:
  """Map ``:module`` project paths to directories using settings.gradle(.kts)."""
  root = root.resolve()
  mapping: dict[str, Path] = {':': root}
  clean = _strip_gradle_comments(text)

  def add(raw: str) -> None:
    project = _normalize_project_path(raw)
    if project in mapping:
      return
    relative = project.lstrip(':').replace(':', os.sep)
    mapping[project] = (root / relative).resolve() if relative else root

  for match in re.finditer(r'\binclude\s*\(([^)]*)\)', clean):
    for item in re.findall(r'["\']([^"\']+)["\']', match.group(1)):
      add(item)
  for match in re.finditer(r'(?m)^\s*include\s+(?!\()([^\n]*)', clean):
    for item in re.findall(r'["\']([^"\']+)["\']', match.group(1)):
      add(item)
  for match in _GRADLE_PROJECT_DIR_RE.finditer(clean):
    mapping[_normalize_project_path(match.group(1))] = (root / match.group(2)).resolve()
  return mapping


def _split_gradle_args(text: str) -> list[str]:
  """Split ``a, b(c, d), "e,f"`` on top-level commas."""
  args: list[str] = []
  depth = 0
  quote = ''
  current: list[str] = []
  for char in text:
    if quote:
      current.append(char)
      if char == quote:
        quote = ''
      continue
    if char in '"\'':
      quote = char
      current.append(char)
      continue
    if char in '([{':
      depth += 1
    elif char in ')]}':
      depth -= 1
    if char == ',' and depth == 0:
      args.append(''.join(current).strip())
      current = []
      continue
    current.append(char)
  tail = ''.join(current).strip()
  if tail:
    args.append(tail)
  return args


def _gradle_path_expression(expression: str, root: Path, variables: dict[str, str],
                            depth: int = 0) -> Path | None:
  """Evaluate the small path-expression subset Gradle repo blocks use.

  Covers ``flatDir { dirs(aarDirectory) }``, ``dirs file("libs")``,
  ``File(rootDir.parentFile, "resource/jar")`` and plain strings.
  """
  text = (expression or '').strip().rstrip(',').strip()
  if depth > 4 or not text:
    return None
  while text.startswith('(') and text.endswith(')'):
    text = text[1:-1].strip()
  if text[:1] in ('"', "'") and text[-1:] == text[:1]:
    literal = text[1:-1]
    path = Path(os.path.expanduser(literal))
    return path.resolve() if path.is_absolute() else (root / path).resolve()
  if text in ('rootDir', 'settingsDir', 'projectDir', 'rootProject.projectDir',
              'rootProject.rootDir'):
    return root
  if text in ('rootDir.parentFile', 'rootDir.parent',
              'rootProject.projectDir.parentFile'):
    return root.parent.resolve()
  match = re.fullmatch(r'(?:new\s+)?(?:File|file)\s*\((.*)\)', text, re.S)
  if match is None:
    match = re.fullmatch(r'(?:rootProject|project|settings)\s*\.\s*file\s*\((.*)\)',
                         text, re.S)
  if match is not None:
    args = _split_gradle_args(match.group(1))
    if len(args) == 1:
      return _gradle_path_expression(args[0], root, variables, depth + 1)
    if len(args) == 2:
      base = _gradle_path_expression(args[0], root, variables, depth + 1)
      literal = args[1].strip().strip('"').strip("'")
      if base is None or not literal:
        return None
      path = Path(os.path.expanduser(literal))
      return path.resolve() if path.is_absolute() else (base / path).resolve()
    return None
  if re.fullmatch(r'[A-Za-z_]\w*', text):
    value = variables.get(text)
    if value is not None:
      return _gradle_path_expression(value, root, variables, depth + 1)
  return None


def parse_gradle_flat_dirs(text: str, root: Path) -> tuple[Path, ...]:
  """``flatDir`` repository directories declared by settings/root build files.

  ``AlbatrossServer`` resolves ``compileOnly("qing.albatross:core-release:1.0@aar")``
  through ``flatDir { dirs(File(rootDir.parentFile, "resource/jar")) }``; those
  AARs are the artifacts matching that tree's own sources.
  """
  clean = _strip_gradle_comments(text)
  root = Path(root).resolve()
  variables = {match.group(1): match.group(2)
               for match in _GRADLE_ASSIGNMENT_RE.finditer(clean)}
  found: list[Path] = []

  def add(argument: str) -> None:
    for raw in _split_gradle_args(argument):
      resolved = _gradle_path_expression(raw, root, variables)
      if resolved is not None and resolved not in found:
        found.append(resolved)

  for match in _GRADLE_FLATDIR_BLOCK_RE.finditer(clean):
    body = match.group(1)
    for dirs in _GRADLE_DIRS_CALL_RE.finditer(body):
      add(dirs.group(1))
    for bare in _GRADLE_DIRS_BARE_RE.finditer(body):
      add(bare.group(1))
  for match in _GRADLE_FLATDIR_CALL_RE.finditer(clean):
    add(match.group(1))
  return tuple(found)


@dataclasses.dataclass(frozen=True)
class GradleDeps:
  """Project dependencies of a plugin module resolved from its Gradle files."""

  enabled: bool = False
  settings: str | None = None
  root: str | None = None
  bundled: tuple[tuple[str, str], ...] = ()
  classpath: tuple[tuple[str, str], ...] = ()
  missing: tuple[str, ...] = ()
  # ``flatDir`` repositories (paths): their jars/AARs are the project's own
  # dependency artifacts, e.g. AlbatrossServer's ``resource/jar``.
  flat_dirs: tuple[str, ...] = ()

  def to_dict(self) -> dict:
    return {
      'enabled': self.enabled,
      'settings': self.settings,
      'root': self.root,
      'flat_dirs': list(self.flat_dirs),
      'bundled': [{'project': project, 'dir': directory}
                  for project, directory in self.bundled],
      'classpath': [{'project': project, 'dir': directory}
                    for project, directory in self.classpath],
      'missing': list(self.missing),
    }


def _gradle_build_file(module_dir: Path) -> Path | None:
  for name in GRADLE_BUILD_FILES:
    candidate = module_dir / name
    if candidate.is_file():
      return candidate
  return None


def _gradle_module_dir(source: Path) -> Path:
  """Directory of the Gradle module that owns *source*."""
  base = source if source.is_dir() else source.parent
  for directory in [base] + list(base.parents)[:6]:
    if _gradle_build_file(directory) is not None:
      return directory
  return base


def gradle_module_version(source) -> str | None:
  """Version declared by the Gradle module that owns *source*.

  Prefers Android's ``versionName``; falls back to a top-level ``version``
  declaration.  Values that are not literal strings (e.g. ``versionName =
  libs.versions.x.get()``) yield ``None``.
  """
  module_dir = _gradle_module_dir(Path(source).expanduser())
  for name in GRADLE_BUILD_FILES:
    build_file = module_dir / name
    if not build_file.is_file():
      continue
    try:
      text = _strip_gradle_comments(build_file.read_text(encoding='utf-8', errors='replace'))
    except OSError:
      return None
    for pattern in (_GRADLE_VERSION_NAME_RE, _GRADLE_PROJECT_VERSION_RE):
      match = pattern.search(text)
      if match and match.group(1).strip():
        return match.group(1).strip()
  return None


def find_gradle_settings(start: Path, explicit: str | None = None) -> Path | None:
  if explicit:
    path = Path(explicit).expanduser()
    if path.is_dir():
      for name in GRADLE_SETTINGS_FILES:
        candidate = path / name
        if candidate.is_file():
          return candidate.resolve()
      raise PluginBuildError(f'no {" / ".join(GRADLE_SETTINGS_FILES)} under {path}')
    if not path.is_file():
      raise PluginBuildError(f'Gradle settings file not found: {explicit}')
    return path.resolve()
  base = start if start.is_dir() else start.parent
  for directory in [base] + list(base.parents)[:8]:
    for name in GRADLE_SETTINGS_FILES:
      candidate = directory / name
      if candidate.is_file():
        return candidate.resolve()
  return None


def _gradle_versions_catalog(root: Path) -> dict[str, str]:
  """``gradle/libs.versions.toml`` ``[versions]`` entries (string values)."""
  try:
    text = (Path(root) / 'gradle' / 'libs.versions.toml').read_text(
      encoding='utf-8', errors='replace')
  except OSError:
    return {}
  versions: dict[str, str] = {}
  section = ''
  for line in text.splitlines():
    stripped = line.strip()
    if stripped.startswith('['):
      section = stripped
      continue
    if section != '[versions]' or '=' not in stripped or stripped.startswith('#'):
      continue
    key, value = stripped.split('=', 1)
    value = value.split('#', 1)[0].strip().strip('"').strip("'")
    if key.strip():
      versions[key.strip()] = value
  return versions


def _java_version_from_expression(expression: str, catalog: dict[str, str]) -> int | None:
  """Resolve a Gradle ``sourceCompatibility`` expression to a language level.

  Handles ``JavaVersion.VERSION_1_8`` / ``VERSION_17`` / ``"1.8"`` / ``17`` and
  catalog references (``libs.versions.javaVersion.get()``).
  """
  text = (expression or '').strip()
  if not text:
    return None
  match = _GRADLE_CATALOG_REF_RE.search(text)
  if match:
    value = catalog.get(match.group(1))
    return _java_version_from_expression(value, {}) if value else None
  match = re.search(r'VERSION_1_(\d+)\b', text)
  if match:
    # JavaVersion.VERSION_1_8 is Java 8, not Java 1.
    return int(match.group(1))
  match = re.search(r'VERSION_(\d+)\b', text)
  if match:
    return int(match.group(1))
  match = re.search(r'\b(\d+)\s*\.\s*(\d+)\b', text)
  if match and int(match.group(1)) == 1:
    return int(match.group(2))
  match = re.search(r'\b(\d{1,2})\b', text)
  if match and 5 <= int(match.group(1)) <= 30:
    return int(match.group(1))
  return None


def gradle_module_java_version(source, catalog: dict[str, str] | None = None) -> int | None:
  """Java language level declared by the Gradle module that owns *source*.

  Framework modules (``app_agent_lib`` & co) compile with Java 17 syntax, so a
  plugin build cannot compile their sources at the plugin's own level.  Reads
  the module's ``sourceCompatibility`` and resolves version-catalog references
  through ``gradle/libs.versions.toml``.  ``None`` when nothing is declared.
  """
  module_dir = _gradle_module_dir(Path(source).expanduser())
  build_file = _gradle_build_file(module_dir)
  if build_file is None:
    return None
  try:
    text = _strip_gradle_comments(build_file.read_text(encoding='utf-8', errors='replace'))
  except OSError:
    return None
  match = _GRADLE_SOURCE_COMPAT_RE.search(text)
  if match is None:
    return None
  if catalog is None:
    settings = find_gradle_settings(module_dir)
    catalog = _gradle_versions_catalog(settings.parent) if settings else {}
  return _java_version_from_expression(match.group(1), catalog)


def gradle_declared_java_versions(source, gradle: GradleDeps) -> dict:
  """Language level declared by every module a plugin build compiles."""
  catalog = _gradle_versions_catalog(Path(gradle.root)) if gradle.root else None

  def declared(directory):
    return gradle_module_java_version(directory, catalog)

  return {
    'plugin': declared(source),
    'bundled': {project: declared(directory) for project, directory in gradle.bundled},
    'classpath': {project: declared(directory) for project, directory in gradle.classpath},
  }


def effective_java_version(base: int, declared) -> int:
  """Highest of *base* and the non-None *declared* module levels."""
  return max([base] + [version for version in declared if version])


def resolve_gradle_project_deps(source: Path, settings: str | None = None,
                                enabled: bool = True) -> GradleDeps:
  """Resolve the module's ``project(...)`` dependencies from build.gradle(.kts).

  ``implementation``/``api``/``runtimeOnly`` dependencies are returned as
  ``bundled`` (their sources are compiled into the plugin dex); ``compileOnly``
  ones are returned as ``classpath`` (the runtime provides them).
  """
  if not enabled:
    return GradleDeps(enabled=False)
  module_dir = _gradle_module_dir(source).resolve()
  settings_path = find_gradle_settings(module_dir, settings)
  flat_dirs: list[str] = []
  if settings_path is not None:
    root = settings_path.parent
    try:
      settings_text = settings_path.read_text(encoding='utf-8', errors='replace')
    except OSError as exc:
      raise PluginBuildError(f'cannot read {settings_path}: {exc}') from exc
    mapping = parse_gradle_settings(settings_text, root)
    flat_texts = [settings_text]
  else:
    if _gradle_build_file(module_dir) is None:
      return GradleDeps(enabled=True)
    root = module_dir.parent.resolve()
    mapping = {':': root, _normalize_project_path(module_dir.name): module_dir}
    flat_texts = []
  root_build_file = _gradle_build_file(root)
  if root_build_file is not None and root_build_file != settings_path:
    try:
      flat_texts.append(root_build_file.read_text(encoding='utf-8', errors='replace'))
    except OSError:
      pass
  for text in flat_texts:
    for directory in parse_gradle_flat_dirs(text, root):
      if str(directory) not in flat_dirs:
        flat_dirs.append(str(directory))

  bundled: list[tuple[str, str]] = []
  classpath_modules: list[tuple[str, str]] = []
  bundled_dirs: dict[str, str] = {}
  classpath_dirs: dict[str, str] = {}
  missing: list[str] = []
  visited: set[tuple[str, str]] = set()
  queue: list[tuple[Path, str]] = [(module_dir, 'bundled')]
  while queue:
    current, mode = queue.pop(0)
    key = (str(current), mode)
    if key in visited:
      continue
    visited.add(key)
    build_file = _gradle_build_file(current)
    if build_file is None:
      continue
    try:
      build_text = build_file.read_text(encoding='utf-8', errors='replace')
    except OSError as exc:
      raise PluginBuildError(f'cannot read {build_file}: {exc}') from exc
    for dependency in parse_gradle_project_dependencies(build_text):
      target = mapping.get(dependency.project)
      if target is None or not target.is_dir():
        if dependency.project not in missing:
          missing.append(dependency.project)
        continue
      target_key = str(target)
      if target == module_dir:
        continue
      if mode == 'bundled' and dependency.kind == 'bundled':
        if target_key in bundled_dirs:
          continue
        if target_key in classpath_dirs:
          # Discovered first as compileOnly but needed in the dex: bundle it.
          classpath_dirs.pop(target_key)
          classpath_modules = [item for item in classpath_modules if item[1] != target_key]
        bundled_dirs[target_key] = dependency.project
        bundled.append((dependency.project, target_key))
        queue.append((target, 'bundled'))
      else:
        if target_key in bundled_dirs or target_key in classpath_dirs:
          continue
        classpath_dirs[target_key] = dependency.project
        classpath_modules.append((dependency.project, target_key))
        queue.append((target, 'classpath'))

  return GradleDeps(
    enabled=True,
    settings=str(settings_path) if settings_path else None,
    root=str(root),
    bundled=tuple(bundled),
    classpath=tuple(classpath_modules),
    missing=tuple(missing),
    flat_dirs=tuple(flat_dirs),
  )


def _dependency_sources(project: str, module_dir: Path) -> list[Path]:
  try:
    _source_precheck(module_dir, [])
    return collect_java_sources(module_dir)
  except PluginBuildError as exc:
    raise PluginBuildError(
      f'Gradle project dependency {project} ({module_dir}) cannot be built from '
      f'source: {exc}'
    ) from exc


def _merge_sources(sources, extra) -> list[Path]:
  merged = list(sources)
  seen = {str(Path(item).resolve()) for item in merged}
  for item in extra:
    key = str(Path(item).resolve())
    if key not in seen:
      seen.add(key)
      merged.append(Path(item))
  return merged


def _module_class_names(module_dir: Path) -> set[str]:
  """Top-level class internal names (a/b/C) declared by a module's Java sources."""
  try:
    sources = collect_java_sources(module_dir)
  except PluginBuildError:
    return set()
  names: set[str] = set()
  for path in sources:
    try:
      text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
      continue
    text = re.sub(r'//[^\n]*|/\*.*?\*/', '', text, flags=re.S)
    package = re.search(r'^\s*package\s+([\w.]+)\s*;', text, re.M)
    prefix = package.group(1).replace('.', '/') + '/' if package else ''
    depth = 0
    position = 0
    for match in _SOURCE_CLASS_DECL_RE.finditer(text):
      depth += text.count('{', position, match.start()) - text.count('}', position, match.start())
      position = match.start()
      if depth == 0:  # only top-level types; nested ones live in Outer$Inner.class
        names.add(prefix + match.group(1))
  return names


def _classpath_class_names(entries) -> set[str]:
  names: set[str] = set()
  for entry in entries:
    path = Path(entry)
    try:
      if path.is_dir():
        for class_file in path.rglob('*.class'):
          names.add(class_file.relative_to(path).with_suffix('').as_posix())
      elif path.is_file():
        with zipfile.ZipFile(path) as archive:
          names.update(name[:-len('.class')] for name in archive.namelist()
                       if name.endswith('.class'))
    except (OSError, zipfile.BadZipFile):
      continue
  return names


def uncovered_project_modules(classpath, modules, namespace: str | None = None) -> list[tuple[str, str]]:
  """compileOnly modules whose classes are not already provided by *classpath*.

  *namespace* 非空时把模块源码里的 canonical 类名映射到目标命名空间再比较：发布
  构建的 classpath 是改名后的 AAR，模块源码仍是 canonical，直接比会误判"未覆盖"
  而把框架源码再编一遍。"""
  index = _classpath_class_names(classpath)
  canonical_prefix = DEFAULT_NAMESPACE.replace('.', '/') + '/'
  renamed_prefix = (namespace or '').replace('.', '/') + '/'
  uncovered = []
  for project, directory in modules:
    names = _module_class_names(Path(directory))
    if namespace and namespace != DEFAULT_NAMESPACE:
      names = {renamed_prefix + name[len(canonical_prefix):]
               if name.startswith(canonical_prefix) else name
               for name in names}
    if not names or not names <= index:
      uncovered.append((project, directory))
  return uncovered


def dex_contains_class(plugin_path, class_name: str) -> bool | None:
  """Return True/False when the dex can be searched, None when unknown."""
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


def _mentions_missing_support(message: str, namespace=None) -> bool:
  """True when javac failed because the AlbatrossPlugin base class is unavailable."""
  agent_package = 'qing.albatross.agent'
  base_simple = 'AlbatrossPlugin'
  if namespace and not class_map.is_canonical(namespace):
    agent_package = namespace + '.' + class_map.map_package(
      namespace, 'agent').replace('/', '.')
    base_simple = class_map.map_relative(
      namespace, 'agent/AlbatrossPlugin').rsplit('/', 1)[-1]
  if f'package {agent_package} does not exist' in message:
    return True
  # 只有 "cannot find symbol ... <基类>" 才是缺基类；构造器/签名不匹配
  # 也会在报错里出现 "class <基类>"，不能一并当缺 support（会给出误导 hint）。
  return 'cannot find symbol' in message and base_simple in message


def _explicit_plugin_class(options: BuildOptions) -> str | None:
  value = (options.plugin_class or '').strip()
  if value and '/' in value:
    raise PluginBuildError(
      f'plugin class must be a dotted name (a.b.C), got {value!r}'
    )
  return value or None


def _validate_plugin_class(output: Path, plugin_class: str | None) -> None:
  if not plugin_class:
    return
  found = dex_contains_class(output, plugin_class)
  if found is False:
    raise PluginBuildError(
      f'plugin class {plugin_class} was not found in {output}; '
      'check --plugin-class or the source tree'
    )


def _source_plugin_classes(source: Path, sources) -> tuple[str, ...]:
  """Best-effort source scan used only by --dry-run (no .class files exist yet)."""
  classes: dict[str, str | None] = {}
  packages: dict[str, str] = {}
  for path in sources:
    try:
      text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
      continue
    text = re.sub(r'//[^\n]*|/\*.*?\*/', '', text, flags=re.S)
    package = re.search(r'^\s*package\s+([\w.]+)\s*;', text, re.M)
    package_name = package.group(1) if package else ''
    for match in re.finditer(
        r'\b(?:public\s+)?(?:abstract\s+|final\s+)*class\s+(\w+)(?:\s+extends\s+([\w.]+))?',
        text,
    ):
      name, super_name = match.group(1), match.group(2)
      fqcn = f'{package_name}.{name}' if package_name else name
      packages[fqcn] = package_name
      classes[fqcn] = super_name
  def reaches(name: str | None, seen=None) -> bool:
    if not name:
      return False
    seen = seen or set()
    if name in seen:
      return False
    seen.add(name)
    if name in ('AlbatrossPlugin', 'qing.albatross.agent.AlbatrossPlugin'):
      return True
    fqcn = name if name in classes else None
    if fqcn is None:
      # Resolve a simple superclass name within the same package.
      for candidate in classes:
        if candidate.rsplit('.', 1)[-1] == name:
          fqcn = candidate
          break
    return reaches(classes.get(fqcn), seen) if fqcn else False
  return tuple(sorted(name for name in classes if reaches(name)))


def _parse_class_names(data: bytes) -> tuple[str | None, str | None] | None:
  """Return (this_class, super_class) internal names from a Java class file."""
  if len(data) < 10 or data[:4] != b'\xca\xfe\xba\xbe':
    return None
  try:
    cp_count = int.from_bytes(data[8:10], 'big')
    pos = 10
    utf8: dict[int, str] = {}
    class_name_index: dict[int, int] = {}
    index = 1
    while index < cp_count:
      tag = data[pos]
      pos += 1
      if tag == 1:  # Utf8
        length = int.from_bytes(data[pos:pos + 2], 'big')
        pos += 2
        utf8[index] = data[pos:pos + length].decode('utf-8', 'replace')
        pos += length
      elif tag in (3, 4):  # Integer, Float
        pos += 4
      elif tag in (5, 6):  # Long, Double (two constant-pool slots)
        pos += 8
        index += 1
      elif tag == 7:  # Class
        class_name_index[index] = int.from_bytes(data[pos:pos + 2], 'big')
        pos += 2
      elif tag in (8, 16, 19, 20):  # String, MethodType, Module, Package
        pos += 2
      elif tag in (9, 10, 11, 12, 17, 18):  # refs, NameAndType, Dynamic, InvokeDynamic
        pos += 4
      elif tag == 15:  # MethodHandle
        pos += 3
      else:
        return None
      index += 1
    pos += 2  # access_flags
    this_index = int.from_bytes(data[pos:pos + 2], 'big')
    super_index = int.from_bytes(data[pos + 2:pos + 4], 'big')

    def resolve(class_index: int) -> str | None:
      name_index = class_name_index.get(class_index)
      return utf8.get(name_index) if name_index is not None else None

    return resolve(this_index), resolve(super_index)
  except (IndexError, ValueError):
    return None


def _plugin_classes_from_entries(entries, restrict_to=None, namespace=None) -> tuple[str, ...]:
  """Find classes whose superclass chain reaches <namespace>/agent/AlbatrossPlugin.

  ``restrict_to`` limits the result to classes defined by the plugin input;
  support/classpath entries can be supplied only to resolve the chain.
  """
  supers: dict[str, str | None] = {}
  for _name, data in entries:
    parsed = _parse_class_names(data)
    if not parsed:
      continue
    this_name, super_name = parsed
    if this_name:
      supers[this_name] = super_name

  super_class = plugin_super(namespace)

  def reaches_plugin(name: str | None) -> bool:
    seen = set()
    while name and name not in seen:
      if name == super_class:
        return True
      seen.add(name)
      name = supers.get(name)
    return False

  names = [name for name in supers if reaches_plugin(name)]
  if restrict_to is not None:
    names = [name for name in names if name in restrict_to]
  return tuple(sorted(name.replace('/', '.') for name in names))


def _class_entries_from_paths(paths):
  """Class entries from jars/dirs (used only to resolve superclass chains)."""
  seen = set()
  for entry in paths:
    if not entry:
      continue
    path = Path(entry)
    try:
      key = str(path.resolve())
    except OSError:
      continue
    if key in seen or not path.exists():
      continue
    seen.add(key)
    if path.is_dir():
      yield from _class_entries_under(path)
    elif path.is_file() and zipfile.is_zipfile(path):
      yield from _class_entries_in_zip(path)


def _class_entries_under(root: Path):
  for path in sorted(root.rglob('*.class')):
    try:
      yield str(path.relative_to(root)), path.read_bytes()
    except OSError:
      continue


def _class_entries_in_zip(path: Path):
  with zipfile.ZipFile(path) as archive:
    for name in archive.namelist():
      if name.endswith('.class') and not name.startswith('META-INF/'):
        yield name, archive.read(name)


_MANIFEST_META_RE = re.compile(r'<meta-data\b[^>]*>', re.IGNORECASE | re.DOTALL)
_MANIFEST_ATTR_RE = re.compile(r'android:(name|value)\s*=\s*[\'"]([^\'"]+)[\'"]', re.IGNORECASE)
_MANIFEST_LABEL_RE = re.compile(
  r'<application\b[^>]*\bandroid:label\s*=\s*[\'"]([^\'"]+)[\'"]', re.IGNORECASE | re.DOTALL)
# meta-data names understood by AlbatrossManager (see its Const.java) and the store.
MANIFEST_PLUGIN_KEYS = {
  'plugin_class': 'plugin_class',
  'plugin_name': 'name',
  'plugin_description': 'description',
  'plugin_author': 'author',
  'plugin_support': 'support',
}


def _manifest_paths(source: Path) -> list[Path]:
  """AndroidManifest.xml candidates, nearest first.

  A single ``.java`` file is normally deep inside a Gradle module
  (``module/src/main/java/demo/Foo.java``), so walking only its parent misses
  the module manifest; find the module whose ``src/main/java`` contains it.
  """
  if source.is_dir():
    base = source
    candidates = [
      base / 'AndroidManifest.xml',
      base / 'src' / 'main' / 'AndroidManifest.xml',
      base.parent / 'AndroidManifest.xml',
      base.parent / 'src' / 'main' / 'AndroidManifest.xml',
    ]
  else:
    path = source.resolve()
    candidates = []
    for parent in path.parents:
      try:
        path.relative_to(parent / 'src' / 'main' / 'java')
      except ValueError:
        continue
      candidates.extend([
        parent / 'src' / 'main' / 'AndroidManifest.xml',
        parent / 'AndroidManifest.xml',
      ])
    # Plain (non-Gradle) layouts: next to the file or up to two levels above.
    candidates.extend([
      path.parent / 'AndroidManifest.xml',
      path.parent / 'src' / 'main' / 'AndroidManifest.xml',
      path.parent.parent / 'AndroidManifest.xml',
      path.parent.parent / 'src' / 'main' / 'AndroidManifest.xml',
    ])
  paths: list[Path] = []
  for path in candidates:
    if path not in paths:
      paths.append(path)
  return paths


def manifest_plugin_metadata(source) -> dict:
  """Read ``plugin_*`` meta-data from an AndroidManifest.xml near *source*.

  Returns keys ``plugin_class``/``name``/``description``/``author``/``support``
  (only the ones present), the same names AlbatrossManager reads from an APK.
  ``name`` falls back to a literal ``android:label`` on ``<application>``.
  """
  metadata: dict = {}
  for path in _manifest_paths(Path(source).expanduser()):
    if not path.is_file():
      continue
    try:
      text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
      continue
    for tag in _MANIFEST_META_RE.findall(text):
      attributes = {key.lower(): value for key, value in _MANIFEST_ATTR_RE.findall(tag)}
      field = MANIFEST_PLUGIN_KEYS.get((attributes.get('name') or '').strip())
      value = (attributes.get('value') or '').strip()
      if field and value and field not in metadata:
        metadata[field] = value
    if 'name' not in metadata:
      label = _MANIFEST_LABEL_RE.search(text)
      if label and label.group(1).strip() and not label.group(1).strip().startswith('@'):
        metadata['name'] = label.group(1).strip()
  return metadata


def _manifest_plugin_class(source: Path) -> str | None:
  """Read plugin_class from a text AndroidManifest.xml near the source."""
  return manifest_plugin_metadata(source).get('plugin_class')


def _select_plugin_class(plugin_classes, manifest_class):
  if manifest_class and (not plugin_classes or manifest_class in plugin_classes):
    return manifest_class, 'manifest'
  if len(plugin_classes) == 1:
    return plugin_classes[0], 'class-scan'
  if manifest_class:
    return manifest_class, 'manifest'
  return None, None


def read_plugin_sidecar(plugin_path) -> dict | None:
  """Read <plugin>.json metadata written by build-plugin (or the repo script)."""
  path = Path(str(plugin_path) + PLUGIN_SIDECAR_SUFFIX)
  try:
    data = json.loads(path.read_text(encoding='utf-8'))
  except (OSError, ValueError):
    return None
  return data if isinstance(data, dict) else None


def _sidecar_plugin_info(plugin_path) -> dict:
  data = read_plugin_sidecar(plugin_path)
  if not data:
    return {}
  classes = data.get('plugin_classes')
  if not isinstance(classes, list):
    classes = []
  classes = [item for item in classes if isinstance(item, str) and item.strip()]
  plugin_class = data.get('plugin_class') or data.get('effective_class')
  if not classes and isinstance(plugin_class, str) and plugin_class.strip():
    classes = [plugin_class.strip()]
  manifest = data.get('manifest')
  if not isinstance(manifest, dict):
    manifest = {}
  return {
    'plugin_classes': tuple(classes),
    'plugin_class': plugin_class if isinstance(plugin_class, str) and plugin_class.strip() else None,
    'manifest_plugin_class': data.get('manifest_plugin_class'),
    'manifest_metadata': dict(manifest),
    'plugin_class_source': 'sidecar' if plugin_class else None,
  }


def _write_sidecar(result: BuildResult) -> str | None:
  path = Path(result.output + PLUGIN_SIDECAR_SUFFIX)
  try:
    digest = hashlib.sha256(Path(result.output).read_bytes()).hexdigest()
  except OSError:
    digest = None
  data = {
    'schema': 1,
    'tool': 'albatross build-plugin',
    'source': result.source,
    'output': result.output,
    'sha256': digest,
    'size': result.size,
    'classes': result.classes,
    'plugin_classes': list(result.plugin_classes),
    'plugin_class': result.plugin_class,
    'plugin_class_source': result.plugin_class_source,
    'manifest_plugin_class': result.manifest_plugin_class,
    'manifest': result.manifest_metadata,
  }
  try:
    path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + '\n',
                    encoding='utf-8')
  except OSError as exc:
    warnings.warn(f'could not write plugin metadata {path}: {exc}', stacklevel=3)
    return None
  return str(path)


def _quote_argfile(value: str) -> str:
  value = str(value)
  if any(char.isspace() for char in value):
    return '"' + value.replace('\\', '\\\\') + '"'
  return value


def _write_argfile(path: Path, files) -> None:
  path.write_text('\n'.join(_quote_argfile(str(item)) for item in files) + '\n', encoding='utf-8')


def _javac_command(toolchain: Toolchain, sources, classes_dir: Path, classpath, sourcepath,
                   java_version: int, argfile: Path) -> list[str]:
  _write_argfile(argfile, sources)
  command = [
    toolchain.javac,
    '-encoding', 'UTF-8',
    '-source', str(java_version),
    '-target', str(java_version),
    '-Xlint:-options',
    '-proc:none',
    '-d', str(classes_dir),
  ]
  # android.jar goes on -classpath rather than -bootclasspath: android.jar has
  # no LambdaMetafactory, so bootclasspath breaks Java 8 lambdas.  java.* comes
  # from the JDK, android.* from android.jar (the same trade-off as
  # script/build_plugin_dex.py in the main repository).
  classpath = [toolchain.android_jar] + list(classpath)
  command += ['-classpath', os.pathsep.join(str(item) for item in classpath)]
  if sourcepath:
    command += ['-sourcepath', os.pathsep.join(str(item) for item in sourcepath)]
  command.append('@' + str(argfile))
  return command


def _run(command, options: BuildOptions, toolchain: Toolchain | None = None) -> None:
  env = _env(options)
  if toolchain and toolchain.java_home:
    env['JAVA_HOME'] = toolchain.java_home
    env['PATH'] = str(Path(toolchain.java_home) / 'bin') + os.pathsep + env.get('PATH', '')
  shell = os.name == 'nt' and str(command[0]).lower().endswith(('.bat', '.cmd'))
  try:
    proc = subprocess.run(
      command, cwd=str(_cwd(options)), env=env, shell=shell,
      capture_output=True, text=True, errors='replace',
    )
  except OSError as exc:
    raise PluginBuildError(f'cannot execute {command[0]}: {exc}') from exc
  if proc.returncode != 0:
    output = ((proc.stdout or '') + (proc.stderr or '')).strip()
    if len(output) > 4000:
      output = output[-4000:]
    raise PluginBuildError(
      f'command failed ({proc.returncode}): {shlex.join(command)}'
      + (f'\n{output}' if output else '')
    )


def _run_javac(toolchain: Toolchain, sources, classes_dir: Path, classpath, sourcepath,
               java_version: int, argfile: Path, options: BuildOptions,
               commands: list[tuple[str, ...]]) -> None:
  """javac at *java_version*, retrying once at the level javac asks for.

  The module's own ``sourceCompatibility`` is the first choice, but it can live
  in a root-level ``subprojects { compileOptions { ... } }`` block that the
  per-module parser cannot see; javac then names the level it needs
  ("use -source 16 or higher").  Nothing was produced by the failed attempt, so
  the output directory is recreated before the retry.
  """
  while True:
    if not options.dry_run:
      if classes_dir.exists():
        shutil.rmtree(classes_dir)
      classes_dir.mkdir(parents=True, exist_ok=True)
    command = _javac_command(toolchain, sources, classes_dir, classpath, sourcepath,
                             java_version, argfile)
    commands.append(tuple(command))
    if options.dry_run:
      return
    try:
      _run(command, options, toolchain)
      return
    except PluginBuildError as exc:
      match = _GRADLE_REQUIRED_SOURCE_RE.search(str(exc))
      if match is None or int(match.group(1)) <= java_version:
        raise
      java_version = int(match.group(1))


def _compile_support(toolchain: Toolchain, sources, classes_dir: Path, classpath,
                     sourcepath, options: BuildOptions) -> tuple[list[tuple[str, ...]], int]:
  classes_dir.mkdir(parents=True, exist_ok=True)
  attempts = [SUPPORT_JAVA_VERSION]
  if SUPPORT_JAVA_FALLBACK != SUPPORT_JAVA_VERSION:
    attempts.append(SUPPORT_JAVA_FALLBACK)
  commands = []
  last_error = None
  for index, version in enumerate(attempts):
    argfile = classes_dir.parent / f'support-{version}.args'
    command = _javac_command(toolchain, sources, classes_dir, classpath, sourcepath, version, argfile)
    commands.append(tuple(command))
    if options.dry_run:
      return commands, version
    try:
      _run(command, options, toolchain)
      return commands, version
    except PluginBuildError as exc:
      last_error = exc
      if index + 1 < len(attempts):
        continue
  raise PluginBuildError(f'failed to compile framework support classes: {last_error}')


def _count_classes(classes_dir: Path) -> int:
  return sum(1 for _ in classes_dir.rglob('*.class'))


def _filter_support_duplicates(plugin_dir: Path, support_dir: Path | None) -> int:
  if support_dir is None:
    return 0
  removed = 0
  for class_file in plugin_dir.rglob('*.class'):
    relative = class_file.relative_to(plugin_dir)
    if (support_dir / relative).is_file():
      class_file.unlink()
      removed += 1
  return removed


def _jar_classes(classes_dir: Path, jar_path: Path) -> int:
  count = 0
  with zipfile.ZipFile(jar_path, 'w', zipfile.ZIP_STORED) as archive:
    for class_file in sorted(classes_dir.rglob('*.class')):
      archive.write(class_file, class_file.relative_to(classes_dir).as_posix())
      count += 1
  return count


def _zip_entries(path: Path) -> list[str]:
  try:
    with zipfile.ZipFile(path) as archive:
      return archive.namelist()
  except (OSError, zipfile.BadZipFile) as exc:
    raise PluginBuildError(f'cannot read {path}: {exc}') from exc


def _dex_entries(path: Path) -> list[str]:
  return [name for name in _zip_entries(path) if re.fullmatch(r'classes\d*\.dex', name)]


def _count_zip_classes(path: Path) -> int:
  return sum(1 for name in _zip_entries(path) if name.endswith('.class'))


def _check_dex(path: Path) -> None:
  try:
    with open(path, 'rb') as fp:
      head = fp.read(4)
  except OSError as exc:
    raise PluginBuildError(f'cannot read dex {path}: {exc}') from exc
  if head != b'dex\n':
    raise PluginBuildError(f'not a dex file: {path}')


def _d8_command(toolchain: Toolchain, jar_or_zip: Path, dex_dir: Path, options: BuildOptions) -> list[str]:
  command = [
    toolchain.d8,
    '--min-api', str(options.min_api),
    '--lib', toolchain.android_jar,
  ]
  if options.debug:
    command.append('--debug')
  command += ['--output', str(dex_dir), str(jar_or_zip)]
  return command


def _finish_dex(dex_dir: Path, output: Path) -> None:
  dex_files = sorted(dex_dir.glob('classes*.dex'))
  if not dex_files:
    raise PluginBuildError(f'd8 produced no dex under {dex_dir}')
  if len(dex_files) > 1:
    names = ', '.join(path.name for path in dex_files)
    raise PluginBuildError(
      f'd8 produced multiple dex files ({names}); the plugin loader expects a single dex. '
      'Reduce the plugin size or split it into a separate module.'
    )
  output.parent.mkdir(parents=True, exist_ok=True)
  shutil.copy2(dex_files[0], output)
  _check_dex(output)


def _resolve_output(source: Path, output: str | None) -> Path:
  if output:
    path = Path(output).expanduser()
    raw = str(output)
    if path.is_dir() or raw.endswith(('/', os.sep)):
      name = (source.stem if source.is_file() else source.name) + '.dex'
      return (path / name).resolve()
    return path.resolve()
  if source.is_file():
    return source.with_suffix('.dex').resolve()
  return (source.parent / (source.name + '.dex')).resolve()


def _result(options: BuildOptions, source: Path, output: Path, *, classes: int, size: int,
            toolchain: Toolchain | None = None, classpath=(), support_sources=(),
            commands=(), work_dir: Path | None = None, plugin_classes=(),
            plugin_class: str | None = None, plugin_class_source: str | None = None,
            manifest_plugin_class: str | None = None,
            gradle_deps: dict | None = None,
            manifest_metadata: dict | None = None) -> BuildResult:
  result = BuildResult(
    output=str(output),
    source=str(source),
    classes=classes,
    size=size,
    dry_run=options.dry_run,
    tools=toolchain.to_dict() if toolchain else {},
    classpath=tuple(str(item) for item in classpath),
    support_sources=tuple(str(item) for item in support_sources),
    commands=tuple(tuple(command) for command in commands),
    work_dir=str(work_dir) if work_dir else None,
    plugin_classes=tuple(plugin_classes),
    plugin_class=plugin_class,
    plugin_class_source=plugin_class_source,
    manifest_plugin_class=manifest_plugin_class,
    gradle_deps=dict(gradle_deps or {}),
    manifest_metadata=dict(manifest_metadata or {}),
  )
  if not options.dry_run and options.require_plugin_class and not result.plugin_class:
    candidates = ', '.join(result.plugin_classes) or 'none'
    raise PluginBuildError(
      f'no AlbatrossPlugin entry class found (candidates: {candidates}); '
      'pass --plugin-class to inject, or rebuild with --framework-source/--classpath, '
      'or drop --require-plugin-class'
    )
  if not options.dry_run and options.write_metadata:
    result.sidecar = _write_sidecar(result)
  return result


def build_plugin(options: BuildOptions) -> BuildResult:
  """Compile *options.source* into a dex and return a :class:`BuildResult`."""
  source = Path(options.source).expanduser()
  if not source.exists():
    raise PluginBuildError(f'source not found: {options.source}')
  source = source.resolve()
  namespace = (options.namespace or active_namespace()).strip().strip('.')
  rename_active = bool(namespace) and namespace != DEFAULT_NAMESPACE
  output = _resolve_output(source, options.output)
  work_dir = Path(tempfile.mkdtemp(prefix='albatross-plugin-'))
  cleanup = not options.keep_intermediate
  commands: list[tuple[str, ...]] = []
  try:
    # A prebuilt dex is copied as-is.
    if source.is_file() and source.suffix.lower() == '.dex':
      _check_dex(source)
      if rename_active:
        # 预编译 dex 里的类名是编译时就固定的；命名空间不一致时加载必失败，
        # 与其等到设备端 NoClassDefFoundError，不如在这里拒绝。
        descriptor = ('L' + plugin_super(namespace) + ';').encode()
        if descriptor not in source.read_bytes():
          raise PluginBuildError(
            f'{source} was built for a different framework namespace; rebuild it from '
            f'source for namespace {namespace} (see --namespace)')
      if not options.dry_run and source != output:
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, output)
      commands.append(('copy', str(source), str(output)))
      info = _sidecar_plugin_info(source)
      explicit_class = _explicit_plugin_class(options)
      if explicit_class:
        info.update(plugin_class=explicit_class, plugin_class_source='explicit')
      result = _result(options, source, output, classes=0,
                       size=output.stat().st_size if output.is_file() and not options.dry_run else 0,
                       commands=commands,
                       work_dir=work_dir if options.keep_intermediate else None,
                       **info)
      if not options.dry_run:
        _validate_plugin_class(output, result.plugin_class)
      return result

    toolchain = resolve_toolchain(options)

    classpath = expand_classpath(split_classpath(options.classpath, _cwd(options)), work_dir)
    if options.use_resource_jars:
      resource_dir = options.resource_dir or default_resource_dir()
      if resource_dir:
        classpath.extend(resource_classpath(resource_dir, work_dir))
      else:
        warnings.warn('resource jars are unavailable; compiling without them', stacklevel=2)

    # Prebuilt jar/zip/apk: run d8 on it, or extract its single classes.dex.
    if source.is_file() and source.suffix.lower() in ('.jar', '.zip', '.apk'):
      dex_entries = _dex_entries(source)
      class_count = _count_zip_classes(source)
      if class_count == 0 and dex_entries:
        if len(dex_entries) > 1:
          raise PluginBuildError(
            f'{source} contains multiple dex files ({", ".join(dex_entries)}); '
            'the plugin loader expects a single dex. Build an APK with gradle instead '
            '(the in-memory loader supports multi-dex APKs).'
          )
        sidecar = _sidecar_plugin_info(source)
        if options.dry_run:
          commands.append(('unzip', str(source), dex_entries[0], str(output)))
          return _result(options, source, output, classes=0, size=0, toolchain=toolchain,
                         classpath=classpath, commands=commands,
                         work_dir=work_dir if options.keep_intermediate else None,
                         **sidecar)
        with zipfile.ZipFile(source) as archive:
          data = archive.read(dex_entries[0])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(data)
        _check_dex(output)
        commands.append(('unzip', str(source), dex_entries[0], str(output)))
        return _result(options, source, output, classes=0, size=len(data), toolchain=toolchain,
                       classpath=classpath, commands=commands,
                       work_dir=work_dir if options.keep_intermediate else None,
                       **sidecar)
      if class_count == 0:
        raise PluginBuildError(f'{source} contains neither .class files nor classes.dex')
      plugin_classes = _plugin_classes_from_entries(
        _class_entries_in_zip(source), namespace=namespace)
      if rename_active and not plugin_classes:
        raise PluginBuildError(
          f'{source} contains no plugin class for namespace {namespace}; a prebuilt '
          'jar/apk cannot be renamed — rebuild the plugin from source (see --namespace)')
      manifest_class = _manifest_plugin_class(source)
      if rename_active and manifest_class:
        manifest_class = rewrite_namespace_source(manifest_class, namespace)
      plugin_class, plugin_class_source = _select_plugin_class(plugin_classes, manifest_class)
      explicit_class = _explicit_plugin_class(options)
      if explicit_class:
        plugin_class, plugin_class_source = explicit_class, 'explicit'
      dex_dir = work_dir / 'dex'
      dex_dir.mkdir()
      command = _d8_command(toolchain, source, dex_dir, options)
      commands.append(tuple(command))
      if options.dry_run:
        return _result(options, source, output, classes=class_count, size=0, toolchain=toolchain,
                       classpath=classpath, commands=commands,
                       work_dir=work_dir if options.keep_intermediate else None,
                       plugin_classes=plugin_classes, plugin_class=plugin_class,
                       plugin_class_source=plugin_class_source,
                       manifest_plugin_class=manifest_class)
      _run(command, options, toolchain)
      _finish_dex(dex_dir, output)
      _validate_plugin_class(output, plugin_class)
      return _result(options, source, output, classes=class_count, size=output.stat().st_size,
                     toolchain=toolchain, classpath=classpath, commands=commands,
                     work_dir=work_dir if options.keep_intermediate else None,
                     plugin_classes=plugin_classes, plugin_class=plugin_class,
                     plugin_class_source=plugin_class_source,
                     manifest_plugin_class=manifest_class)

    sources = collect_java_sources(source)
    _source_precheck(source, sources)
    plugin_sources = sources
    gradle = resolve_gradle_project_deps(
      source, options.gradle_settings, options.use_gradle_deps,
    )
    declared_java = gradle_declared_java_versions(source, gradle)
    # 工程自己声明在 flatDir 里的 jar/AAR（AlbatrossServer：../resource/jar）就是
    # 和这棵树源码配套的框架类，必须排在 CLI 自带 albatross.jar 前面——否则资源
    # jar 版本比源码新/旧时，源码编依赖会报 "cannot find symbol"。
    flat_entries = gradle_flat_classpath(gradle, work_dir)
    if flat_entries:
      classpath = flat_entries + classpath
    # 框架模块（app_agent_lib 等）源码用了 Java 16+ 语法（instanceof 模式匹配），
    # 按插件自己的 -source 8 编必然失败：每个模块按自己 build.gradle 的
    # sourceCompatibility 编（javac 仍会自动升到它提示的更高档，见 _run_javac）。
    plugin_java_version = effective_java_version(
      options.java_version,
      [declared_java['plugin'], *declared_java['bundled'].values()],
    )
    for project, directory in gradle.bundled:
      sources = _merge_sources(sources, _dependency_sources(project, Path(directory)))
    gradle_payload = gradle.to_dict()
    gradle_payload['java_versions'] = declared_java
    manifest_metadata = manifest_plugin_metadata(source)
    manifest_class = manifest_metadata.get('plugin_class')
    if rename_active and manifest_class:
      # manifest 里的入口类名是 canonical（插件 APK 没重编）；编译后的类名跟着命名空间走。
      manifest_class = rewrite_namespace_source(manifest_class, namespace)
    need_support = not classpath_contains(classpath, support_class(namespace))
    support_sources = []
    support_roots = []
    support_dir = None
    if need_support:
      support_sources, support_roots = find_framework_sources(
        options.framework_sources, _cwd(options), source,
      )
      if support_sources:
        support_dir = work_dir / 'support'
        support_commands, _ = _compile_support(
          toolchain, support_sources, support_dir, classpath, support_roots, options,
        )
        commands.extend(support_commands)
        classpath = [str(support_dir)] + classpath
      elif not options.dry_run:
        warnings.warn(
          'AlbatrossPlugin was not found on the classpath and no framework source was '
          'detected; ' + SUPPORT_HINT,
          stacklevel=2,
        )

    # compileOnly project(...) dependencies are provided by the runtime: compile them
    # into a classpath-only directory, never into the plugin dex.
    if gradle.classpath:
      uncovered = uncovered_project_modules(
        classpath, gradle.classpath, namespace if rename_active else None)
      dep_sources: list[Path] = []
      for project, directory in uncovered:
        dep_sources.extend(_dependency_sources(project, Path(directory)))
      if dep_sources:
        deps_dir = work_dir / 'project-deps'
        deps_argfile = work_dir / 'project-deps.args'
        dep_java_version = effective_java_version(
          options.java_version,
          [declared_java['classpath'].get(project) for project, _directory in uncovered],
        )
        try:
          _run_javac(toolchain, dep_sources, deps_dir, classpath, [], dep_java_version,
                     deps_argfile, options, commands)
        except PluginBuildError as exc:
          names = ', '.join(project for project, _directory in uncovered)
          raise PluginBuildError(
            f'failed to compile Gradle compileOnly project dependencies ({names}): {exc}'
          ) from exc
        classpath = [str(deps_dir)] + classpath
        gradle_payload['compiled'] = [project for project, _directory in uncovered]

    own_package_map = {}
    own_fqcn_map = {}
    if rename_active:
      own_package_map, own_fqcn_map, own_package_classes = plugin_source_identities(
        plugin_sources, namespace)
    if rename_active and not options.dry_run:
      # 插件作者按 canonical API 写；编译前把源码前缀改写到目标命名空间，否则 javac
      # 找不到 support 类（classpath 里只有改名后的框架）。javac 允许源文件目录与
      # package 不一致（显式文件列表），这里按文件序号放临时目录，保留文件名。
      rewritten_sources: list[Path] = []
      rewritten_root = work_dir / 'rewritten-src'
      rewritten = 0
      plugin_source_set = {str(Path(path).resolve()) for path in plugin_sources}
      for index, path in enumerate(sources):
        path = Path(path)
        try:
          text = path.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):
          rewritten_sources.append(path)
          continue
        new_text = text
        target_name = path.name
        if str(path.resolve()) in plugin_source_set:
          new_text = rewrite_plugin_source_text(
            new_text, namespace, own_package_map, own_fqcn_map, own_package_classes)
          package_match = _PLUGIN_PACKAGE_RE.search(text)
          package = package_match.group(1) if package_match else ''
          canonical_primary = (package + '.' if package else '') + path.stem
          mapped_primary = own_fqcn_map.get(canonical_primary)
          if mapped_primary:
            target_name = mapped_primary.rpartition('.')[2] + path.suffix
        new_text = rewrite_namespace_source(new_text, namespace)
        if new_text == text and target_name == path.name:
          rewritten_sources.append(path)
          continue
        target = rewritten_root / str(index) / target_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_text, encoding='utf-8')
        rewritten_sources.append(target)
        rewritten += 1
      if rewritten:
        commands.append(('rewrite-namespace', namespace, f'{rewritten} sources'))
      sources = rewritten_sources

    plugin_dir = work_dir / 'classes'
    argfile = work_dir / 'plugin.args'
    # 插件源码 + 打进 dex 的 project(...) 依赖共用一次 javac，语言级别取两者的高者。
    try:
      _run_javac(toolchain, sources, plugin_dir, classpath, support_roots,
                 plugin_java_version, argfile, options, commands)
    except PluginBuildError as exc:
      message = str(exc)
      if _mentions_missing_support(message, namespace if rename_active else None):
        message += '\n' + SUPPORT_HINT
      if gradle.missing:
        message += ('\nunresolved Gradle project dependencies: '
                    + ', '.join(gradle.missing)
                    + ' (pass --gradle-settings <settings.gradle(.kts)> or --classpath <jar>)')
      raise PluginBuildError(message) from exc

    def mapped_class_name(name):
      if not name or not rename_active:
        return name
      return (own_fqcn_map.get(name)
              or class_map.map_framework_fqcn(namespace, name))

    if options.dry_run:
      dex_dir = work_dir / 'dex'
      commands.append(tuple(_d8_command(toolchain, work_dir / 'plugin.jar', dex_dir, options)))
      explicit_class = _explicit_plugin_class(options)
      if explicit_class:
        plugin_class, plugin_class_source = mapped_class_name(explicit_class), 'explicit'
      else:
        plugin_classes = [mapped_class_name(name)
                          for name in _source_plugin_classes(source, plugin_sources)]
        plugin_class, plugin_class_source = _select_plugin_class(
          plugin_classes, mapped_class_name(manifest_class))
      return _result(options, source, output, classes=0, size=0, toolchain=toolchain,
                     classpath=classpath, support_sources=support_sources,
                     commands=commands, work_dir=work_dir if options.keep_intermediate else None,
                     plugin_classes=plugin_classes if not explicit_class else (),
                     plugin_class=plugin_class,
                     plugin_class_source=plugin_class_source,
                     manifest_plugin_class=manifest_class, gradle_deps=gradle_payload,
                     manifest_metadata=manifest_metadata)
    _filter_support_duplicates(plugin_dir, support_dir)
    class_count = _count_classes(plugin_dir)
    if class_count == 0:
      raise PluginBuildError(f'javac produced no classes for {source}')

    plugin_entries = list(_class_entries_under(plugin_dir))
    plugin_names = set()
    for _name, data in plugin_entries:
      parsed = _parse_class_names(data)
      if parsed and parsed[0]:
        plugin_names.add(parsed[0])
    lookup_paths = list(classpath)
    if support_dir is not None:
      lookup_paths.insert(0, str(support_dir))
    # Bundled project dependencies are compiled into the same dex: only classes that
    # come from the plugin module itself may be treated as candidate entry points.
    own_names = _module_class_names(source)
    if rename_active and own_names:
      # 编译前源码被改写过，class 文件里的类名是目标命名空间；own_names 是从原始
      # （canonical）源码算的，比较前先映射过去（包段 + 类名）。
      own_names = {own_fqcn_map.get(name)
                   or class_map.map_framework_fqcn(namespace, name)
                   for name in own_names}
    candidates = plugin_names & own_names if own_names else plugin_names
    plugin_classes = _plugin_classes_from_entries(
      plugin_entries + list(_class_entries_from_paths(lookup_paths)),
      restrict_to=candidates or plugin_names,
      namespace=namespace,
    )
    manifest_class = manifest_metadata.get('plugin_class')
    if rename_active and manifest_class:
      manifest_class = (own_fqcn_map.get(manifest_class)
                        or class_map.map_framework_fqcn(namespace, manifest_class))
    plugin_class, plugin_class_source = _select_plugin_class(plugin_classes, manifest_class)
    explicit_class = _explicit_plugin_class(options)
    if explicit_class:
      plugin_class, plugin_class_source = mapped_class_name(explicit_class), 'explicit'

    jar_path = work_dir / 'plugin.jar'
    _jar_classes(plugin_dir, jar_path)
    dex_dir = work_dir / 'dex'
    dex_dir.mkdir()
    d8_command = _d8_command(toolchain, jar_path, dex_dir, options)
    commands.append(tuple(d8_command))
    _run(d8_command, options, toolchain)
    _finish_dex(dex_dir, output)
    _validate_plugin_class(output, plugin_class)
    return _result(options, source, output, classes=class_count, size=output.stat().st_size,
                   toolchain=toolchain, classpath=classpath, support_sources=support_sources,
                   commands=commands, work_dir=work_dir if options.keep_intermediate else None,
                   plugin_classes=plugin_classes, plugin_class=plugin_class,
                   plugin_class_source=plugin_class_source,
                   manifest_plugin_class=manifest_class, gradle_deps=gradle_payload,
                   manifest_metadata=manifest_metadata)
  finally:
    if cleanup:
      shutil.rmtree(work_dir, ignore_errors=True)
