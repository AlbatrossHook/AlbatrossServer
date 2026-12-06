import unittest
from unittest import mock

from albatross import device


ENDPOINT = '192.0.2.10:5555'


class RecoveryProbeCoordinatorTest(unittest.TestCase):

  def test_recovery_probe_uses_independent_exponential_backoff(self):
    coordinator = device._AdbConnectionCoordinator(
      1, 45, 100, recovery_probe_interval=5,
      recovery_probe_max_interval=20,
    )
    coordinator.record_failure(ENDPOINT, 0)

    self.assertEqual((False, 1), coordinator.recovery_probe_due(ENDPOINT, 4))
    self.assertEqual((True, 0), coordinator.recovery_probe_due(ENDPOINT, 5))

    attempts, delay = coordinator.record_recovery_probe(ENDPOINT, 5, False)
    self.assertEqual((1, 10), (attempts, delay))
    self.assertEqual((False, 1), coordinator.recovery_probe_due(ENDPOINT, 14))
    self.assertEqual((True, 0), coordinator.recovery_probe_due(ENDPOINT, 15))

    attempts, delay = coordinator.record_recovery_probe(ENDPOINT, 15, True)
    self.assertEqual((2, 20), (attempts, delay))
    snapshot = coordinator.snapshot(now=15)['endpoints'][ENDPOINT]
    self.assertTrue(snapshot['quarantined'])
    self.assertTrue(snapshot['last_recovery_probe_ok'])
    self.assertEqual(20, snapshot['recovery_probe_remaining'])

  def test_failed_real_connect_restarts_backoff_after_command_finishes(self):
    coordinator = device._AdbConnectionCoordinator(
      1, 45, 100, recovery_probe_interval=5,
      recovery_probe_max_interval=20,
    )
    coordinator.record_failure(ENDPOINT, 0)
    coordinator.record_recovery_probe(ENDPOINT, 5, True)

    coordinator.record_failure(ENDPOINT, 12)

    self.assertEqual((False, 1), coordinator.recovery_probe_due(ENDPOINT, 21))
    self.assertEqual((True, 0), coordinator.recovery_probe_due(ENDPOINT, 22))


class TryConnectRecoveryProbeTest(unittest.TestCase):

  def setUp(self):
    self.coordinator = device._AdbConnectionCoordinator(
      1, 45, 100, recovery_probe_interval=5,
      recovery_probe_max_interval=20,
    )
    self.coordinator.record_failure(ENDPOINT, 0)
    self.config = mock.patch.multiple(
      device.AdbConfig,
      adb_connect_enabled=True,
      adb_transport_owner=True,
      adb_tcp_probe_enabled=True,
      adb_tcp_probe_timeout=0.1,
      adb_server_ports=(5037,),
      connection_coordinator=self.coordinator,
    )
    self.config.start()
    self.addCleanup(self.config.stop)

  def test_quarantine_skips_recovery_probe_before_it_is_due(self):
    with mock.patch.object(device.time, 'monotonic', return_value=4), \
        mock.patch.object(device, 'probe_tcp_endpoint') as probe, \
        mock.patch.object(device, 'run_adb_result') as run_adb:
      self.assertFalse(device.try_connect(ENDPOINT))

    probe.assert_not_called()
    run_adb.assert_not_called()

  def test_failed_recovery_probe_keeps_quarantine_without_adb_cleanup(self):
    with mock.patch.object(device.time, 'monotonic', return_value=5), \
        mock.patch.object(device, 'probe_tcp_endpoint', return_value=False), \
        mock.patch.object(device, 'run_adb_result') as run_adb, \
        mock.patch.object(device, '_clear_transport') as clear_transport:
      self.assertFalse(device.try_connect(ENDPOINT))

    run_adb.assert_not_called()
    clear_transport.assert_not_called()
    snapshot = self.coordinator.snapshot(now=5)['endpoints'][ENDPOINT]
    self.assertTrue(snapshot['quarantined'])
    self.assertEqual(1, snapshot['failures'])
    self.assertEqual(1, snapshot['recovery_probe_attempts'])
    self.assertEqual(10, snapshot['recovery_probe_remaining'])

  def test_open_tcp_port_does_not_clear_quarantine_when_verification_fails(self):
    connect_result = device.AdbCommandResult(
      0, f'connected to {ENDPOINT}\n'.encode(), device.AdbErrorCode.OK, 1,
    )
    verify_result = device.AdbCommandResult(
      1, b'offline', device.AdbErrorCode.COMMAND_FAILED, 2,
    )
    with mock.patch.object(device.time, 'monotonic', return_value=5), \
        mock.patch.object(device, 'probe_tcp_endpoint', return_value=True), \
        mock.patch.object(device, 'run_adb_result', return_value=connect_result), \
        mock.patch.object(device, '_verify_transport', return_value=verify_result), \
        mock.patch.object(device, '_clear_transport') as clear_transport:
      self.assertFalse(device.try_connect(ENDPOINT))

    clear_transport.assert_called_once_with(ENDPOINT)
    snapshot = self.coordinator.snapshot(now=5)['endpoints'][ENDPOINT]
    self.assertTrue(snapshot['quarantined'])
    self.assertEqual(2, snapshot['failures'])
    self.assertEqual(1, snapshot['recovery_probe_attempts'])
    self.assertTrue(snapshot['last_recovery_probe_ok'])

  def test_verified_connection_clears_quarantine(self):
    connect_result = device.AdbCommandResult(
      0, f'connected to {ENDPOINT}\n'.encode(), device.AdbErrorCode.OK, 1,
    )
    verify_result = device.AdbCommandResult(
      0, b'albatross_adb_ready\n', device.AdbErrorCode.OK, 2,
    )
    with mock.patch.object(device.time, 'monotonic', return_value=5), \
        mock.patch.object(device, 'probe_tcp_endpoint', return_value=True), \
        mock.patch.object(device, 'run_adb_result', return_value=connect_result), \
        mock.patch.object(device, '_verify_transport', return_value=verify_result):
      self.assertTrue(device.try_connect(ENDPOINT))

    snapshot = self.coordinator.snapshot(now=5)['endpoints'][ENDPOINT]
    self.assertFalse(snapshot['quarantined'])
    self.assertEqual(0, snapshot['failures'])
    self.assertTrue(snapshot['transport_registered'])
    self.assertEqual(0, snapshot['recovery_probe_attempts'])


if __name__ == '__main__':
  unittest.main()
