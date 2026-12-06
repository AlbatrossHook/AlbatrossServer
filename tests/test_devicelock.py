import os
import tempfile
import time
import unittest
from pathlib import Path

from albatross.devicelock import DeviceLock, DeviceLockError


def write_script(tmp: Path, body: str) -> Path:
  path = tmp / 'device_lock.sh'
  path.write_text('#!/bin/sh\n' + body, encoding='utf-8')
  path.chmod(0o755)
  return path


class DeviceLockTest(unittest.TestCase):

  def setUp(self):
    self._temp = tempfile.TemporaryDirectory()
    self.addCleanup(self._temp.cleanup)
    self.tmp = Path(self._temp.name)
    self.log = self.tmp / 'calls.log'

  def test_pick_acquire_heartbeat_release(self):
    script = write_script(self.tmp, f'''
echo "$@" >> "{self.log}"
case "$1" in
  pick) echo emulator-9999 ;;
esac
exit 0
''')
    lock = DeviceLock(script=str(script), owner='test')
    serial = lock.acquire()
    self.assertEqual('emulator-9999', serial)
    lock.start_heartbeat(interval=0.05)
    time.sleep(0.12)
    lock.release()
    calls = self.log.read_text()
    self.assertIn('pick', calls)
    self.assertIn('heartbeat emulator-9999', calls)
    self.assertIn('release emulator-9999', calls)
    self.assertIsNone(lock.serial)

  def test_busy_device_has_code(self):
    script = write_script(self.tmp, '''
case "$1" in
  pick) echo "device busy" >&2; exit 3 ;;
esac
exit 0
''')
    lock = DeviceLock(script=str(script), owner='test')
    with self.assertRaises(DeviceLockError) as ctx:
      lock.acquire()
    self.assertEqual('device_busy', ctx.exception.code)

  def test_explicit_serial_uses_acquire(self):
    script = write_script(self.tmp, f'''
echo "$@" >> "{self.log}"
exit 0
''')
    lock = DeviceLock(script=str(script), owner='test')
    self.assertEqual('emulator-1', lock.acquire('emulator-1'))
    self.assertIn('acquire emulator-1', self.log.read_text())

  def test_missing_script(self):
    lock = DeviceLock(script=str(self.tmp / 'missing.sh'), owner='test')
    with self.assertRaises(DeviceLockError) as ctx:
      lock.acquire()
    self.assertEqual('device_lock_missing', ctx.exception.code)


if __name__ == '__main__':
  unittest.main()
