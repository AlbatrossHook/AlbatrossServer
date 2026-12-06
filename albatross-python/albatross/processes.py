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
"""Java process discovery and selection for multi-process apps.

``uid_processes`` reports the kernel comm name (``/proc/<pid>/status``
``Name:``), which Android truncates to 15 characters; a package such as
``qing.albatross.demo64`` and its ``:remote`` process can therefore look
identical.  The full process name is read from ``/proc/<pid>/cmdline`` and
used for selection, with comm kept as a fallback.
"""
from __future__ import annotations

import dataclasses

from .exceptions import AlbatrossException


class ProcessSelectionError(AlbatrossException):
  code = 'process_selection'

  def __init__(self, message, processes=()):
    super().__init__(message)
    self.processes = list(processes)


class NoRunningProcessError(ProcessSelectionError):
  code = 'no_process'


class NotInjectedError(ProcessSelectionError):
  code = 'not_injected'


class ProcessNotFoundError(ProcessSelectionError):
  code = 'process_not_found'


class AmbiguousProcessError(ProcessSelectionError):
  code = 'ambiguous_process'


@dataclasses.dataclass(frozen=True)
class ProcessInfo:
  pid: int
  name: str
  comm: str = ''
  is_java: bool = True
  address: str | None = None

  @property
  def injected(self) -> bool:
    return bool(self.address)

  def label(self) -> str:
    name = self.name or self.comm or '?'
    suffix = ' (injected)' if self.injected else ''
    return f'{self.pid} {name}{suffix}'

  def to_dict(self) -> dict:
    return {
      'pid': self.pid,
      'name': self.name,
      'comm': self.comm,
      'is_java': self.is_java,
      'address': self.address,
      'injected': self.injected,
    }


def process_candidates(processes) -> list[dict]:
  return [item.to_dict() if isinstance(item, ProcessInfo) else dict(item) for item in processes]


def describe_processes(processes) -> str:
  return '\n'.join(f'  [#{index}] {item.label()}' for index, item in enumerate(processes, 1))


def _cmdline(device, pid: int) -> str:
  """Full process name from /proc/<pid>/cmdline (first argv element)."""
  try:
    text = device.shell(f'cat /proc/{pid}/cmdline 2>/dev/null')
  except Exception:
    return ''
  if not text:
    return ''
  first = text.split('\x00', 1)[0].strip()
  if first.startswith('/'):
    first = first.rsplit('/', 1)[-1]
  return first


def list_processes(device, target=None, *, uid=None, include_address=True) -> list[ProcessInfo]:
  """List the Java processes of *target* (or *uid*) with full names."""
  if uid is None:
    if not target:
      return []
    try:
      uid = device.get_package_uid(target)
    except Exception:
      return []
  if not uid:
    return []
  try:
    raw = device.client.uid_processes(uid, True) or []
  except Exception:
    return []
  result = []
  for entry in raw:
    if isinstance(entry, dict):
      pid = entry.get('pid')
      comm = entry.get('name') or ''
      is_java = bool(entry.get('is_java', True))
    else:
      pid = entry
      comm = ''
      is_java = True
    if not pid or not is_java:
      continue
    name = _cmdline(device, pid) or comm
    address = None
    if include_address:
      try:
        address = device.client.get_address(pid) or None
      except Exception:
        address = None
    result.append(ProcessInfo(pid=int(pid), name=name, comm=comm,
                              is_java=is_java, address=address))
  result.sort(key=lambda item: item.pid)
  return result


def describe_process(device, pid: int, target=None) -> ProcessInfo:
  address = None
  try:
    address = device.client.get_address(pid) or None
  except Exception:
    pass
  name = _cmdline(device, pid)
  return ProcessInfo(pid=int(pid), name=name, comm=name, address=address)


def select_process(processes, spec=None, *, target=None, first=False) -> ProcessInfo:
  """Pick one process by pid, ``#index`` (1-based), name or name substring.

  Without *spec*, a single process is used; otherwise the process whose full
  name (or comm) equals *target* is preferred.  Anything else is ambiguous and
  raises with the candidate list; ``first=True`` is the explicit escape hatch.
  """
  processes = list(processes or [])
  if not processes:
    raise NoRunningProcessError(f'no running Java process for {target or "the target"}', ())
  if spec is not None and spec != '':
    text = str(spec).strip()
    if text.isdigit():
      pid = int(text)
      matches = [item for item in processes if item.pid == pid]
    elif text.startswith('#') and text[1:].isdigit():
      index = int(text[1:])
      if not 1 <= index <= len(processes):
        raise ProcessNotFoundError(
          f'process index {text} is out of range (1..{len(processes)})', processes)
      return processes[index - 1]
    else:
      lowered = text.lower()
      exact = [item for item in processes
               if item.name == text or item.comm == text]
      # ``--process search`` should mean the ``:search`` process, not every
      # name containing "search" (the package name often does).
      suffix = [item for item in processes
                if (item.name or '').rsplit(':', 1)[-1].lower() == lowered
                or (item.comm or '').rsplit(':', 1)[-1].lower() == lowered]
      matches = exact or suffix or [item for item in processes
                                    if lowered in (item.name or '').lower()
                                    or lowered in (item.comm or '').lower()]
    if not matches:
      raise ProcessNotFoundError(
        f'no Java process matches {spec!r}; candidates:\n{describe_processes(processes)}',
        processes)
    if len(matches) > 1:
      raise AmbiguousProcessError(
        f'process {spec!r} matches {len(matches)} processes; be more specific:\n'
        + describe_processes(matches), matches)
    return matches[0]
  if len(processes) == 1:
    return processes[0]
  if target:
    main = [item for item in processes
            if item.name == target or item.comm == target]
    if len(main) == 1:
      return main[0]
  if first:
    return processes[0]
  raise AmbiguousProcessError(
    f'multiple Java processes for {target or "the target"}; choose one with '
    f'--process <pid|#index|name> (or --first):\n{describe_processes(processes)}',
    processes)
