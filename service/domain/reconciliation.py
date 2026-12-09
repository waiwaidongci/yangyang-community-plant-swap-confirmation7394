"""Full-word alias for :mod:`service.domain.reconcile`."""
from .reconcile import *  # noqa: F401,F403
from . import reconcile as _core

# Re-export every public attribute explicitly for static importers.
globals().update({name: getattr(_core, name)
                  for name in dir(_core) if not name.startswith('_')})
