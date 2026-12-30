"""Process ownership for local native workflows."""

from penguin.system.process_owner import (
    local_process_owner as native_owner,
    owner_has_exited,
)

__all__ = ["native_owner", "owner_has_exited"]
