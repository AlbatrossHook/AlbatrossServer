import os
import site


def dependency_site_paths() -> list[str]:
  """Directories that hold this interpreter's third-party dependencies.

  The CLI/wheel tests run with an isolated ``HOME`` so that config bootstrap
  cannot read the developer's ``~/.albatross``.  On hosts where ``toml`` and
  ``watchdog`` are installed in the user site (``~/.local/...``), isolating
  HOME also hides them from ``sys.path``; add those directories back
  explicitly so the tests exercise the package rather than the environment.
  """
  candidates = []
  try:
    candidates.append(site.getusersitepackages())
  except Exception:
    pass
  try:
    candidates.extend(site.getsitepackages())
  except Exception:
    pass
  result = []
  for path in candidates:
    if path and os.path.isdir(path) and path not in result:
      result.append(path)
  return result


def pythonpath(*roots) -> str:
  entries = [str(root) for root in roots if root]
  entries.extend(dependency_site_paths())
  return os.pathsep.join(entries)
