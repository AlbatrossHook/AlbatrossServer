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
"""Setuptools build hook: bundle the Android payload into the wheel.

Metadata lives in ``pyproject.toml``; this file only adds one step.  When a
self-contained install is requested (the default), the runtime payload from
``resource/`` (or a staged ``albatross/_resources``) is copied into
``albatross/_resources`` inside the wheel, which is where
``albatross.resources`` looks for it at runtime.

Knobs:
  ALBATROSS_BUNDLE_RESOURCES=0        build a payload-free ("slim") wheel
  ALBATROSS_BUNDLE_RESOURCE_DIR=DIR   bundle payload from DIR instead of ./resource
"""
import importlib.util
import os
import re
import shutil
import sys
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py as _build_py

ROOT = Path(__file__).resolve().parent
PACKAGE_DIR = ROOT / 'albatross-python' / 'albatross'
DEFAULT_RESOURCE_DIR = ROOT / 'resource'

sys.path.insert(0, str(ROOT / 'script'))
try:
  import build_info as build_provenance  # noqa: E402
except ModuleNotFoundError:
  build_provenance = None


def _read_version() -> str:
  text = (PACKAGE_DIR / '__init__.py').read_text(encoding='utf-8')
  match = re.search(r'^__version__\s*=\s*[\'"]([^\'"]+)[\'"]', text, re.MULTILINE)
  if not match:
    raise RuntimeError('cannot find __version__')
  return match.group(1)


def _load_resource_tools():
  # resources.py is deliberately stdlib-only so it can be loaded without the
  # package (whose import pulls in toml/device code).
  spec = importlib.util.spec_from_file_location('_albatross_build_resources', PACKAGE_DIR / 'resources.py')
  module = importlib.util.module_from_spec(spec)
  # dataclasses resolves annotations via sys.modules[cls.__module__]; register
  # the module before executing it.
  sys.modules[spec.name] = module
  spec.loader.exec_module(module)
  return module


def _truthy(value: str) -> bool:
  return value.strip().lower() not in ('0', 'false', 'no', 'off', '')


def _bundled_source_root():
  staged = PACKAGE_DIR / '_resources'
  if staged.is_dir():
    return staged
  configured = os.environ.get('ALBATROSS_BUNDLE_RESOURCE_DIR')
  source = Path(configured).expanduser() if configured else DEFAULT_RESOURCE_DIR
  return source if source.is_dir() else None


class build_py(_build_py):
  """Copy the validated Android payload next to the Python package."""

  def run(self):
    super().run()
    package_root = Path(self.build_lib) / 'albatross'
    resource_root = _bundled_source_root()
    staged_info = PACKAGE_DIR / '_build_info.json'
    if staged_info.is_file():
      package_root.mkdir(parents=True, exist_ok=True)
      shutil.copy2(staged_info, package_root / '_build_info.json')
    elif build_provenance is None:
      print('albatross: warning: script/build_info.py is unavailable; skipping build info',
            file=sys.stderr)
    else:
      manifest = (build_provenance.read_json(resource_root / build_provenance.MANIFEST_NAME)
                  if resource_root else None)
      try:
        version = _read_version()
        info = build_provenance.make_wheel_manifest(
          ROOT, version, resource_root, resource_manifest=manifest,
          build_script='setup.py',
        )
        info['version'] = version
        info['public_version'] = version
        build_provenance.write_json(package_root / '_build_info.json', info)
      except Exception as exc:
        print(f'albatross: warning: cannot write build info: {exc}', file=sys.stderr)

    # CModule 虚拟头（albatross cmodule lint 用）: script/build_wheel.py 已把
    # resource/cmodule_headers/ 暂存进包目录，这里照 _resources 同款拷进 build_lib。
    # 与 Android 载荷相互独立 —— slim 构建（--slim / ALBATROSS_BUNDLE_RESOURCES=0）
    # 也要带上，否则 wheel 里没有 manifest.json，cmodule lint 直接报环境错误。
    staged_headers = PACKAGE_DIR / '_cmodule_headers'
    if staged_headers.is_dir():
      headers_root = package_root / '_cmodule_headers'
      if headers_root.exists():
        shutil.rmtree(headers_root)
      shutil.copytree(staged_headers, headers_root)

    if not _truthy(os.environ.get('ALBATROSS_BUNDLE_RESOURCES', '1')):
      print('albatross: bundling disabled (ALBATROSS_BUNDLE_RESOURCES=0)', file=sys.stderr)
      return

    tools = _load_resource_tools()
    bundled = package_root / tools.BUNDLED_DIR_NAME

    staged = PACKAGE_DIR / tools.BUNDLED_DIR_NAME
    if staged.is_dir():
      source = staged
    else:
      configured = os.environ.get('ALBATROSS_BUNDLE_RESOURCE_DIR')
      source = Path(configured).expanduser() if configured else DEFAULT_RESOURCE_DIR
      if not source.is_dir():
        print(
          f'albatross: warning: {source} not found; the wheel will not bundle the Android payload. '
          'Set ALBATROSS_RESOURCE_DIR at runtime, or build with script/build_wheel.py.',
          file=sys.stderr,
        )
        return
      report = tools.validate_resource_dir(source)
      if not report.ok:
        print(f'albatross: warning: {report.summary()}', file=sys.stderr)

    copied = 0
    for relative in tools.iter_payload_files(source):
      target = bundled / relative
      target.parent.mkdir(parents=True, exist_ok=True)
      shutil.copy2(source / relative, target)
      copied += 1
    if copied:
      print(f'albatross: bundled {copied} payload file(s) from {source}', file=sys.stderr)
    else:
      print(f'albatross: warning: no payload files found under {source}', file=sys.stderr)


setup(cmdclass={'build_py': build_py})
