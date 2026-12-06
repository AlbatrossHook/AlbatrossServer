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
"""Read the build provenance embedded by script/build_wheel.py or setup.py."""
from __future__ import annotations

import importlib.resources
import json
from pathlib import Path


def get_build_info() -> dict:
  """Return ``_build_info.json`` from the installed package, or {}."""
  try:
    resource = importlib.resources.files(__package__).joinpath('_build_info.json')
    with resource.open('r', encoding='utf-8') as fp:
      data = json.load(fp)
  except (OSError, ValueError, AttributeError, TypeError):
    return {}
  return data if isinstance(data, dict) else {}


def _describe_role(info: dict, role: str) -> str:
  item = info.get(role) or {}
  commit = item.get('commit') or 'unknown'
  details = []
  if item.get('branch'):
    details.append(str(item['branch']))
  if item.get('dirty') is True:
    details.append('dirty')
  elif item.get('dirty') is False:
    details.append('clean')
  return commit + (f" ({', '.join(details)})" if details else '')


def _payload_summary(info: dict) -> str | None:
  payload = info.get('payload') or {}
  files = payload.get('files') or {}
  if not files:
    return None
  abis = sorted({name.split('/')[1] for name in files
                 if name.startswith('jniLibs/') and '/' in name})
  dex = sum(1 for name in files if name.startswith('agent/') and name.endswith('.dex'))
  jar = 'albatross.jar' if any(name.endswith('jar/albatross.jar') for name in files) else None
  parts = []
  if abis:
    parts.append(f'{len(abis)} ABI')
  if dex:
    parts.append(f'{dex} dex')
  if jar:
    parts.append(jar)
  parts.append(f'{len(files)} files')
  return ', '.join(parts)


def format_build_info(info: dict | None = None) -> str:
  info = info if info is not None else get_build_info()
  if not info:
    return 'build info unavailable (source checkout or wheel built without build info)'
  version = info.get('version') or info.get('public_version') or 'unknown'
  lines = [f"albatross-server {version}"]
  lines.append(f"server:            {_describe_role(info, 'server')}")
  lines.append(f"albatross:         {_describe_role(info, 'framework')}")
  lines.append(f"albatross-android: {_describe_role(info, 'android')}")
  payload = _payload_summary(info)
  if payload:
    lines.append(f"payload:           {payload}")
  build = info.get('build') or {}
  if build.get('built_at'):
    python = f", python {build['python']}" if build.get('python') else ''
    lines.append(f"built:             {build['built_at']}{python}")
  return '\n'.join(lines)


def load_resource_build_info(resource_root) -> dict:
  """Read resource/build_info.json next to a payload directory."""
  path = Path(resource_root) / 'build_info.json'
  try:
    data = json.loads(path.read_text(encoding='utf-8'))
  except (OSError, ValueError):
    return {}
  return data if isinstance(data, dict) else {}
