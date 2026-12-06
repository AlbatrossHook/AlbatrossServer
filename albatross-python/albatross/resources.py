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
"""Discovery and validation of the Android payload that ships in `resource/`.

Keep this module standard-library only: ``script/build_wheel.py`` loads it
directly by path, without importing the ``albatross`` package, so the wheel
builder keeps working in a bare Python environment.

Layout (mirrored inside the wheel as ``albatross/_resources/``)::

  resource/
    jniLibs/<abi>/albatross_server
    jniLibs/<abi>/libalbatross_base.so
    agent/app_agent.dex
    agent/system_server.dex
    plugins/plugin_demo.apk      (optional)
    jar/*.aar                    (optional, Java build inputs)
"""
from __future__ import annotations

import dataclasses
import os
import struct
from pathlib import Path

BUNDLED_DIR_NAME = '_resources'

ABI_ORDER = ('arm64-v8a', 'armeabi-v7a', 'x86_64', 'x86')
ABI_ELF_MACHINE = {
  'arm64-v8a': 183,  # EM_AARCH64
  'armeabi-v7a': 40,  # EM_ARM
  'x86_64': 62,  # EM_X86_64
  'x86': 3,  # EM_386
}
ABI_ELF_CLASS = {
  'arm64-v8a': 2,  # ELFCLASS64
  'armeabi-v7a': 1,  # ELFCLASS32
  'x86_64': 2,
  'x86': 1,
}
ABI_FILES = ('albatross_server', 'libalbatross_base.so')
AGENT_FILES = ('app_agent.dex', 'system_server.dex')
DEMO_PLUGIN = 'plugins/plugin_demo.apk'

_ELF_CLASS_NAMES = {1: 'ELF32', 2: 'ELF64'}


def ensure_trailing_sep(path) -> str:
  path = str(path)
  return path if path.endswith(os.sep) else path + os.sep


def bundled_resource_dir(package_file) -> Path:
  """Directory that holds the payload bundled into an installed wheel."""
  return Path(package_file).resolve().parent / BUNDLED_DIR_NAME


def source_resource_dir(package_file) -> Path:
  """`<repo>/resource` when running from a source checkout."""
  package_dir = Path(package_file).resolve().parent
  # <repo>/albatross-python/albatross/<file> -> parents[1] == <repo>
  return package_dir.parents[1] / 'resource'


def find_resource_dir(package_file, configured=None, environ=None) -> str | None:
  """Return the first usable resource root, or ``None``.

  Order: configured ``resource_dir`` -> ``ALBATROSS_RESOURCE_DIR`` ->
  bundled payload (installed wheel) -> ``<repo>/resource`` (source checkout).
  The result always ends with a path separator because callers concatenate
  paths directly.
  """
  environ = os.environ if environ is None else environ
  if configured:
    if os.path.isdir(str(configured)):
      return ensure_trailing_sep(configured)
  env_value = environ.get('ALBATROSS_RESOURCE_DIR')
  if env_value and os.path.isdir(str(env_value)):
    return ensure_trailing_sep(env_value)
  bundled = bundled_resource_dir(package_file)
  if bundled.is_dir():
    return ensure_trailing_sep(bundled)
  source = source_resource_dir(package_file)
  if source.is_dir():
    return ensure_trailing_sep(source)
  return None


def missing_resource_message(package_file, configured=None, environ=None) -> str:
  environ = os.environ if environ is None else environ
  bundled = bundled_resource_dir(package_file)
  source = source_resource_dir(package_file)
  env_value = environ.get('ALBATROSS_RESOURCE_DIR')
  return (
    'Albatross resource payload not found. Checked: '
    f'configured resource_dir={configured!r}, '
    f'ALBATROSS_RESOURCE_DIR={env_value!r}, '
    f'bundled={str(bundled)!r}, '
    f'source={str(source)!r}. '
    'Install a self-contained wheel built with `python3 script/build_wheel.py`, '
    'or download the release resource package and point resource_dir / '
    'ALBATROSS_RESOURCE_DIR at the directory containing jniLibs/ and agent/.'
  )


def read_elf_identity(path) -> tuple[int, int] | None:
  """Return ``(EI_CLASS, e_machine)`` for an ELF file, else ``None``."""
  try:
    with open(path, 'rb') as fp:
      header = fp.read(20)
  except OSError:
    return None
  if len(header) < 20 or header[:4] != b'\x7fELF':
    return None
  ei_class = header[4]
  ei_data = header[5]
  if ei_data == 1:
    endian = '<'
  elif ei_data == 2:
    endian = '>'
  else:
    return None
  e_machine = struct.unpack_from(endian + 'H', header, 18)[0]
  return ei_class, e_machine


def _check_elf(path: Path, abi: str, rel: str) -> str | None:
  identity = read_elf_identity(path)
  if identity is None:
    return f'{rel}: not an ELF file'
  ei_class, e_machine = identity
  expected_class = ABI_ELF_CLASS[abi]
  expected_machine = ABI_ELF_MACHINE[abi]
  if ei_class != expected_class or e_machine != expected_machine:
    return (
      f'{rel}: {_ELF_CLASS_NAMES.get(ei_class, ei_class)}/e_machine={e_machine}, '
      f'expected {_ELF_CLASS_NAMES[expected_class]}/e_machine={expected_machine} ({abi})'
    )
  return None


def _check_magic(path: Path, rel: str, magic: bytes, kind: str) -> str | None:
  try:
    with open(path, 'rb') as fp:
      head = fp.read(len(magic))
  except OSError as exc:
    return f'{rel}: cannot read ({exc})'
  if head != magic:
    return f'{rel}: not a {kind} file'
  return None


def _check_agent_file(path: Path, rel: str) -> str | None:
  """Agent payloads may be a raw .dex or an APK/JAR containing classes.dex."""
  try:
    with open(path, 'rb') as fp:
      head = fp.read(4)
  except OSError as exc:
    return f'{rel}: cannot read ({exc})'
  if head == b'dex\n' or head[:2] == b'PK':
    return None
  return f'{rel}: not a dex/apk file'


AGENT_ONLY_MARKER = b'no plugin, agent only'


def _read_agent_dex(path: Path):
  """Return the raw dex bytes of app_agent.dex, or None for archives."""
  data = path.read_bytes()
  if data[:4] == b'dex\n':
    return data
  if data[:2] != b'PK':
    return None
  import io
  import zipfile
  try:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
      return b''.join(archive.read(name) for name in archive.namelist()
                      if name.startswith('classes') and name.endswith('.dex'))
  except (OSError, zipfile.BadZipFile):
    return None


def agent_only_supported(root) -> bool | None:
  """Whether app_agent.dex contains the no-plugin (agent-only) branch."""
  path = Path(root) / 'agent' / 'app_agent.dex'
  if not path.is_file():
    return None
  try:
    data = _read_agent_dex(path)
  except OSError:
    return None
  if data is None:
    return None
  return AGENT_ONLY_MARKER in data


def system_server_dex_is_raw(root) -> bool | None:
  path = Path(root) / 'agent' / 'system_server.dex'
  if not path.is_file():
    return None
  try:
    with open(path, 'rb') as fp:
      return fp.read(4) == b'dex\n'
  except OSError:
    return None


@dataclasses.dataclass(frozen=True)
class ResourceValidation:
  root: str
  abis: tuple[str, ...] = ()
  missing: tuple[str, ...] = ()
  invalid: tuple[str, ...] = ()
  optional_missing: tuple[str, ...] = ()
  agent_only: bool | None = None
  system_server_raw: bool | None = None
  warnings: tuple[str, ...] = ()

  @property
  def ok(self) -> bool:
    return not self.missing and not self.invalid

  def to_dict(self) -> dict:
    return {
      'root': self.root,
      'ok': self.ok,
      'abis': list(self.abis),
      'missing': list(self.missing),
      'invalid': list(self.invalid),
      'optional_missing': list(self.optional_missing),
      'agent_only': self.agent_only,
      'system_server_raw': self.system_server_raw,
      'warnings': list(self.warnings),
    }

  def summary(self) -> str:
    if self.ok:
      text = f'resource payload OK at {self.root} (ABIs: {", ".join(self.abis)})'
      text += f'; agent-only: {"yes" if self.agent_only else "no" if self.agent_only is False else "?"}'
      if self.optional_missing:
        text += f'; optional missing: {", ".join(self.optional_missing)}'
      if self.warnings:
        text += '; warnings: ' + '; '.join(self.warnings)
      return text
    parts = []
    if self.missing:
      parts.append('missing: ' + ', '.join(self.missing))
    if self.invalid:
      parts.append('invalid: ' + '; '.join(self.invalid))
    return f'resource payload incomplete at {self.root}: ' + ' | '.join(parts)


def validate_resource_dir(root, require_all_abis: bool = True, check_binaries: bool = True) -> ResourceValidation:
  """Check that *root* contains a usable payload.

  ``require_all_abis=False`` accepts a payload with a subset of ABIs (useful
  for single-device testing); the missing-ABI entries are still reported.
  ``check_binaries=False`` only checks that the files exist.
  """
  root_path = Path(root)
  if not root_path.is_dir():
    return ResourceValidation(root=str(root), missing=(f'{root_path} (not a directory)',))

  missing = []
  invalid = []
  present_abis = []
  for abi in ABI_ORDER:
    abi_dir = root_path / 'jniLibs' / abi
    if not abi_dir.is_dir():
      if require_all_abis:
        missing.extend(f'jniLibs/{abi}/{name}' for name in ABI_FILES)
      continue
    present_abis.append(abi)
    for name in ABI_FILES:
      rel = f'jniLibs/{abi}/{name}'
      path = root_path / rel
      if not path.is_file():
        missing.append(rel)
        continue
      if check_binaries:
        problem = _check_elf(path, abi, rel)
        if problem:
          invalid.append(problem)

  for name in AGENT_FILES:
    rel = f'agent/{name}'
    path = root_path / rel
    if not path.is_file():
      missing.append(rel)
      continue
    if check_binaries:
      problem = _check_agent_file(path, rel)
      if problem:
        invalid.append(problem)

  optional_missing = []
  if not present_abis:
    missing.append('jniLibs/<abi>/ (no ABI directory found)')
  plugin = root_path / DEMO_PLUGIN
  if not plugin.is_file():
    optional_missing.append(DEMO_PLUGIN)
  elif check_binaries:
    problem = _check_magic(plugin, DEMO_PLUGIN, b'PK\x03\x04', 'zip/apk')
    if problem:
      invalid.append(problem)
  jar_dir = root_path / 'jar'
  if not jar_dir.is_dir() or not (list(jar_dir.glob('*.aar')) or list(jar_dir.glob('*.jar'))):
    optional_missing.append('jar/*.aar')

  agent_only = agent_only_supported(root_path) if check_binaries else None
  system_server_raw = system_server_dex_is_raw(root_path) if check_binaries else None
  warnings = []
  if agent_only is False:
    warnings.append('agent-only injection is unsupported by this payload '
                    '(agent dex predates the no-plugin path; rebuild resource)')
  if system_server_raw is False:
    warnings.append('system_server.dex is an archive; launch needs a raw dex '
                    '(merge it with d8)')

  return ResourceValidation(
    root=str(root),
    abis=tuple(present_abis),
    missing=tuple(missing),
    invalid=tuple(invalid),
    optional_missing=tuple(optional_missing),
    agent_only=agent_only,
    system_server_raw=system_server_raw,
    warnings=tuple(warnings),
  )


def iter_payload_files(root):
  """Yield paths relative to *root* for every file that belongs in a wheel.

  Only runtime payload is returned; README placeholders and unrelated files
  under ``resource/`` are skipped.
  """
  root_path = Path(root)
  for abi in ABI_ORDER:
    for name in ABI_FILES:
      rel = Path('jniLibs') / abi / name
      if (root_path / rel).is_file():
        yield rel
  for name in AGENT_FILES:
    rel = Path('agent') / name
    if (root_path / rel).is_file():
      yield rel
  plugin = Path(DEMO_PLUGIN)
  if (root_path / plugin).is_file():
    yield plugin
  jar_dir = root_path / 'jar'
  if jar_dir.is_dir():
    combined = jar_dir / 'albatross.jar'
    if combined.is_file():
      # albatross.jar already contains every AAR's classes; the AARs are only
      # build inputs (or a fallback for old resources) and would duplicate them.
      yield combined.relative_to(root_path)
      for path in sorted(jar_dir.glob('*.jar')):
        if path.name != combined.name:
          yield path.relative_to(root_path)
    else:
      for path in sorted(jar_dir.glob('*.aar')):
        yield path.relative_to(root_path)
      for path in sorted(jar_dir.glob('*.jar')):
        yield path.relative_to(root_path)
  manifest = root_path / 'build_info.json'
  if manifest.is_file():
    yield manifest.relative_to(root_path)
  # 发布构建写下的 Java 命名空间（canonical 构建可能没有）：客户端默认类名从这里
  # 派生，wheel 才能开箱即用。
  namespace = root_path / 'namespace.json'
  if namespace.is_file():
    yield namespace.relative_to(root_path)
  # 混淆构建的派生值（log tag / agent 版本前缀）：客户端按它过滤日志、扫 dex 读版本。
  obfuscation = root_path / 'obfuscation.json'
  if obfuscation.is_file():
    yield obfuscation.relative_to(root_path)
  # P4（native 方法名）载荷的映射 + 声明集合；只有 --obf-methods-dex 发布才写。
  native_methods = root_path / 'native_methods.json'
  if native_methods.is_file():
    yield native_methods.relative_to(root_path)
