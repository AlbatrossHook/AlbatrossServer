import unittest

from albatross.processes import (AmbiguousProcessError, NoRunningProcessError,
                                 ProcessInfo, ProcessNotFoundError,
                                 describe_process, list_processes, select_process)


class FakeClient:
  def __init__(self, processes, addresses=None):
    self.processes = processes
    self.addresses = addresses or {}

  def uid_processes(self, uid, only_java):
    return self.processes

  def get_address(self, pid):
    return self.addresses.get(pid, '')


class FakeDevice:
  def __init__(self, processes, addresses=None, names=None, uid=10123):
    self.client = FakeClient(processes, addresses)
    self.uid = uid
    self.names = names or {}

  def get_package_uid(self, target):
    return self.uid

  def shell(self, command, *args, **kwargs):
    for pid, name in self.names.items():
      if f'/proc/{pid}/cmdline' in command:
        return name + '\x00extra'
    return ''


def proc(pid, name, address=None):
  return ProcessInfo(pid=pid, name=name, comm=name, address=address)


class ListProcessesTest(unittest.TestCase):

  def test_uses_full_cmdline_and_address(self):
    device = FakeDevice(
      [{'pid': 2, 'name': 'truncated', 'is_java': 1},
       {'pid': 1, 'name': 'truncated', 'is_java': 1}],
      addresses={1: 'albatross_1'},
      names={1: 'pkg', 2: 'pkg:remote'},
    )
    processes = list_processes(device, 'pkg')
    self.assertEqual([1, 2], [item.pid for item in processes])
    self.assertEqual(['pkg', 'pkg:remote'], [item.name for item in processes])
    self.assertTrue(processes[0].injected)
    self.assertFalse(processes[1].injected)

  def test_falls_back_to_comm(self):
    device = FakeDevice([{'pid': 7, 'name': 'comm', 'is_java': 1}])
    processes = list_processes(device, 'pkg')
    self.assertEqual('comm', processes[0].name)

  def test_skips_non_java_and_unknown_uid(self):
    device = FakeDevice([{'pid': 1, 'name': 'x', 'is_java': 0}])
    self.assertEqual([], list_processes(device, 'pkg'))
    device.uid = None
    self.assertEqual([], list_processes(device, 'pkg'))

  def test_describe_process(self):
    device = FakeDevice([], addresses={5: 'albatross_5'}, names={5: 'pkg:remote'})
    item = describe_process(device, 5, 'pkg')
    self.assertEqual(5, item.pid)
    self.assertEqual('pkg:remote', item.name)
    self.assertTrue(item.injected)


class SelectProcessTest(unittest.TestCase):

  def setUp(self):
    self.processes = [proc(1, 'pkg'), proc(2, 'pkg:remote'), proc(3, 'pkg:worker')]

  def test_single_process(self):
    self.assertEqual(1, select_process([proc(1, 'pkg')]).pid)

  def test_prefers_main_process(self):
    self.assertEqual(1, select_process(self.processes, target='pkg').pid)

  def test_first_escape_hatch(self):
    self.assertEqual(2, select_process(self.processes[1:], first=True).pid)

  def test_pid_and_index(self):
    self.assertEqual(2, select_process(self.processes, '2').pid)
    self.assertEqual(3, select_process(self.processes, '#3').pid)

  def test_name_and_substring(self):
    self.assertEqual(2, select_process(self.processes, 'pkg:remote').pid)
    self.assertEqual(3, select_process(self.processes, 'worker').pid)

  def test_suffix_wins_over_package_substring(self):
    processes = [proc(1, 'com.google.android.googlequicksearchbox:interactor'),
                 proc(2, 'com.google.android.googlequicksearchbox:search')]
    self.assertEqual(2, select_process(processes, 'search').pid)
    self.assertEqual(1, select_process(processes, 'interactor').pid)

  def test_ambiguous_without_spec(self):
    with self.assertRaises(AmbiguousProcessError) as ctx:
      select_process(self.processes[1:], target='other')
    self.assertIn('multiple Java processes', str(ctx.exception))
    self.assertEqual(2, len(ctx.exception.processes))

  def test_ambiguous_substring(self):
    with self.assertRaises(AmbiguousProcessError):
      select_process(self.processes, 'pkg:')

  def test_not_found(self):
    with self.assertRaises(ProcessNotFoundError):
      select_process(self.processes, 'missing')
    with self.assertRaises(ProcessNotFoundError):
      select_process(self.processes, '#9')

  def test_no_process(self):
    with self.assertRaises(NoRunningProcessError):
      select_process([], target='pkg')

  def test_info_dict_and_label(self):
    item = ProcessInfo(pid=1, name='pkg', comm='pkg', address='a')
    self.assertEqual('1 pkg (injected)', item.label())
    self.assertTrue(item.to_dict()['injected'])


if __name__ == '__main__':
  unittest.main()
