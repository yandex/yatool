"""Managed Larry delivery channels, shared with the standalone launcher."""

import enum
from pathlib import Path

CHANNEL_FILENAME = 'release-channel'
GRPC_ENDPOINT_GENERATION = 3


class ManagedChannel(str, enum.Enum):
    BETA = 'larry-betta'
    STABLE = 'larry-latest'

    # System Python 3.6 imports this module before the launcher can switch interpreters.
    def client_address(self, address: 'str | None', *, local_default: 'str | None' = 'local:') -> 'str | None':
        if address == 'local:':
            return (
                f'grpc:local:ya_make/larry-{GRPC_ENDPOINT_GENERATION}'
                if self == ManagedChannel.STABLE
                else local_default
            )
        return address


def installed_channel(root: Path) -> ManagedChannel:
    try:
        channel = (root / CHANNEL_FILENAME).read_text(encoding='ascii').strip()
    except FileNotFoundError:
        # Installations created before channel selection always used beta.
        return ManagedChannel.BETA
    return ManagedChannel(channel)
