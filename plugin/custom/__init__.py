"""Select a per-session adapter without trusting the user's route alias."""

from .agy import Antigravity
from .base import Adapter
from .kiro import Kiro

ADAPTERS = (Kiro, Antigravity)


def adapter_for(hello, command):
    for client in ADAPTERS:
        adapter = client.detect(hello, command)
        if adapter is not None:
            return adapter
    return Adapter()