# Copyright 2025 QingWan (qingwanmail@foxmail.com)
#
# Licensed under the Apache License, Version 2.0 (the "License");
"""class_map 派生碰撞 fail-closed 回归。"""
import unittest

from albatross import class_map as cm


class ClassMapCollisionTest(unittest.TestCase):

  def test_own_package_collision_fails_closed(self):
    original = cm._derive
    try:
      cm._derive = lambda namespace, fqcn: 'CollideAbc'
      with self.assertRaises(cm.ClassMapError):
        cm.map_fqcn_set('zz1.qq2', ('qing.albatross.core.A', 'qing.albatross.core.B'))
    finally:
      cm._derive = original


if __name__ == '__main__':
  unittest.main()
