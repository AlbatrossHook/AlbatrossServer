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
"""Optional integration with script/device_lock.sh (multi-session safety).

The wheel does not bundle the repository script; set ``ALBATROSS_DEVICE_LOCK``
to its path (or run from a checkout) and pass ``--lock`` to the CLI.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
from pathlib import Path

from .exceptions import AlbatrossException


class DeviceLockError(AlbatrossException):
  code = 'device_lock'

  def __init__(self, message, code=None, detail=None):
    super().__init__(message)
    if code:
      self.code = code
    self.detail = detail


def find_lock_script(explicit=None):
  if explicit:
    return explicit if os.path.isfile(explicit) else None
  env = os.environ.get('ALBATROSS_DEVICE_LOCK')
  if env:
    return env if os.path.isfile(env) else None
  candidates = []
  try:
    here = Path(__file__).resolve()
    # <repo>/binding/albatross-server/albatross-python/albatross/devicelock.py
    for parent in list(here.parents)[:6]:
      candidates.append(parent / 'script' / 'device_lock.sh')
  except (OSError, RuntimeError):
    pass
  cwd = Path.cwd()
  for parent in [cwd, *list(cwd.parents)[:5]]:
    candidates.append(parent / 'script' / 'device_lock.sh')
  for candidate in candidates:
    if candidate.is_file():
      return str(candidate)
  found = shutil.which('device_lock.sh')
  return found


class DeviceLock:
  """Acquire/heartbeat/release a device through script/device_lock.sh."""

  def __init__(self, *, purpose='albatross CLI', expect='30m', owner=None,
               script=None, adb=None):
    self.script = find_lock_script(script)
    self.purpose = purpose
    self.expect = expect
    self.owner = owner or f'cli:{os.getpid()}'
    self.adb = adb or os.environ.get('ADB_BIN') or 'adb'
    self.serial = None
    self._stop = threading.Event()
    self._thread = None
    self.last_error = None

  def _require_script(self):
    if not self.script:
      raise DeviceLockError(
        'device lock script not found; set ALBATROSS_DEVICE_LOCK or pass a '
        'path to script/device_lock.sh', code='device_lock_missing')
    return self.script

  def _run(self, *args, timeout=120):
    script = self._require_script()
    env = dict(os.environ)
    env['ADB_BIN'] = self.adb
    proc = subprocess.run([script, *args], capture_output=True, text=True,
                          timeout=timeout, env=env)
    return proc.returncode, (proc.stdout or '') + (proc.stderr or '')

  def acquire(self, serial=None, exclude=None):
    if serial:
      rc, output = self._run('acquire', str(serial), '--purpose', self.purpose,
                             '--expect', self.expect, '--owner', self.owner, '--quiet')
      if rc == 3:
        raise DeviceLockError('device is busy', code='device_busy', detail=output.strip())
      if rc == 6:
        raise DeviceLockError('device is offline or cannot be resolved',
                              code='device_offline', detail=output.strip())
      if rc == 4:
        raise DeviceLockError('device lock was lost', code='device_lock_lost',
                              detail=output.strip())
      if rc != 0:
        raise DeviceLockError(f'device acquire failed (rc={rc})',
                              detail=output.strip())
      self.serial = str(serial)
      return self.serial
    command = ['pick', '--purpose', self.purpose, '--expect', self.expect,
               '--owner', self.owner, '--quiet']
    if exclude:
      command.extend(['--exclude', exclude])
    rc, output = self._run(*command)
    if rc == 3:
      raise DeviceLockError('no free device', code='device_busy', detail=output.strip())
    if rc == 6:
      raise DeviceLockError('no online device', code='device_offline', detail=output.strip())
    if rc != 0:
      raise DeviceLockError(f'device pick failed (rc={rc})', detail=output.strip())
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
      raise DeviceLockError('device pick returned no serial')
    self.serial = lines[-1]
    return self.serial

  def heartbeat(self):
    if not self.serial:
      return
    rc, output = self._run('heartbeat', self.serial, '--owner', self.owner, '--quiet')
    if rc != 0:
      self.last_error = output.strip() or f'heartbeat failed (rc={rc})'

  def start_heartbeat(self, interval=60):
    self._stop.clear()
    if self._thread and self._thread.is_alive():
      return self._thread

    def loop():
      while not self._stop.wait(interval):
        self.heartbeat()

    self._thread = threading.Thread(target=loop, name='device-lock-heartbeat',
                                    daemon=True)
    self._thread.start()
    return self._thread

  def release(self):
    self._stop.set()
    if self._thread is not None:
      self._thread.join(timeout=2)
      self._thread = None
    if not self.serial:
      return
    try:
      self._run('release', self.serial, '--owner', self.owner, '--quiet')
    except Exception:
      pass
    finally:
      self.serial = None
