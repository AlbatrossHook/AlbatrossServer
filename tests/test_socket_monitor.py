import os
import socket
import subprocess
import sys
import threading
import unittest

import albatross
from albatross import rpc_client
from albatross.rpc_client import RpcClient, get_monitor


PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(albatross.__file__)))


def child_env():
  env = dict(os.environ)
  env['PYTHONPATH'] = PACKAGE_ROOT + os.pathsep + env.get('PYTHONPATH', '')
  return env


class SocketMonitorExitTest(unittest.TestCase):

  def tearDown(self):
    rpc_client.close_monitor()

  def test_monitor_thread_is_daemon(self):
    monitor = get_monitor()
    self.assertTrue(monitor.daemon)

  def test_interpreter_exits_without_destroy(self):
    # 解释器退出时 threading._shutdown() 先 join 非 daemon 线程、之后才跑
    # atexit——monitor 一旦不是 daemon，脚本正常结束（不调 albatross.destroy
    # 也不 os._exit）就会永久挂住，atexit 里的 destroy 永远没机会执行。
    code = (
      'from albatross.rpc_client import get_monitor\n'
      'monitor = get_monitor()\n'
      'assert monitor.daemon\n'
      'print("child done")\n'
    )
    proc = subprocess.run(
      [sys.executable, '-c', code],
      cwd=PACKAGE_ROOT, env=child_env(),
      stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
    )
    self.assertEqual(0, proc.returncode, proc.stderr)
    self.assertIn('child done', proc.stdout)

  def test_peek_does_not_recreate_closed_monitor(self):
    monitor = get_monitor()
    rpc_client.close_monitor()
    self.assertIsNone(rpc_client.global_socket_monitor)
    self.assertFalse(monitor.is_alive())

    self.assertIsNone(rpc_client.get_monitor(create=False))
    self.assertIsNone(rpc_client.global_socket_monitor)
    self.assertFalse(any(t.name == 'socket monitor' for t in threading.enumerate()))

  def test_client_close_after_monitor_destroy_does_not_restart_it(self):
    get_monitor()
    rpc_client.close_monitor()

    client = object.__new__(RpcClient)
    client.sock, peer = socket.socketpair()
    client.subscriber = None
    client.on_close_callbacks = {}
    self.addCleanup(peer.close)
    client.close()

    self.assertIsNone(rpc_client.global_socket_monitor)
    self.assertFalse(any(t.name == 'socket monitor' for t in threading.enumerate()))


if __name__ == '__main__':
  unittest.main()
