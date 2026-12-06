import struct
from pathlib import Path

from albatross import resources


def write_fake_elf(path: Path, abi: str, machine: int | None = None, elf_class: int | None = None) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  header = bytearray(64)
  header[:4] = b'\x7fELF'
  header[4] = resources.ABI_ELF_CLASS[abi] if elf_class is None else elf_class
  header[5] = 1  # little endian
  struct.pack_into('<H', header, 18, resources.ABI_ELF_MACHINE[abi] if machine is None else machine)
  path.write_bytes(bytes(header))


def make_payload(root, abis=resources.ABI_ORDER, agent: bool = True, plugin: bool = True, jars: bool = True) -> Path:
  """Create a tiny but structurally valid resource/ tree."""
  root = Path(root)
  for abi in abis:
    for name in resources.ABI_FILES:
      write_fake_elf(root / 'jniLibs' / abi / name, abi)
  if agent:
    for name in resources.AGENT_FILES:
      path = root / 'agent' / name
      path.parent.mkdir(parents=True, exist_ok=True)
      path.write_bytes(b'dex\n035\x00' + b'\x00' * 64)
  if plugin:
    path = root / resources.DEMO_PLUGIN
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'PK\x03\x04' + b'\x00' * 64)
  if jars:
    for name in ('demo-release.aar', 'agent-classes.jar'):
      path = root / 'jar' / name
      path.parent.mkdir(parents=True, exist_ok=True)
      path.write_bytes(b'PK\x03\x04' + b'\x00' * 64)
  return root
