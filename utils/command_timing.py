"""Keep a small window of command latencies without writing to a database."""

from collections import defaultdict, deque
from math import ceil
from time import perf_counter


_STARTED_AT = "esi_command_started_at"
_ACK_MS = "esi_command_ack_ms"
_RECENT_SAMPLES = 64


async def defer_with_timing(interaction, **kwargs):
    await interaction.response.defer(**kwargs)
    started_at = interaction.extras.get(_STARTED_AT)
    if started_at is not None:
        interaction.extras[_ACK_MS] = (perf_counter() - started_at) * 1000


def _p95(values):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[ceil(len(ordered) * 0.95) - 1], 1)


class CommandTimings:
    def __init__(self):
        self._recent = defaultdict(lambda: deque(maxlen=_RECENT_SAMPLES))

    def start(self, interaction):
        interaction.extras[_STARTED_AT] = perf_counter()

    def finish(self, interaction, command_name, *, failed=False):
        started_at = interaction.extras.pop(_STARTED_AT, None)
        if started_at is None:
            return
        elapsed = (perf_counter() - started_at) * 1000
        acknowledgement = interaction.extras.pop(_ACK_MS, None)
        self._recent[command_name].append((elapsed, acknowledgement, failed))

    def summary(self):
        commands = {}
        for name, samples in self._recent.items():
            ack_times = [ack for _, ack, _ in samples if ack is not None]
            commands[name] = {
                "samples": len(samples),
                "failed": sum(failed for _, _, failed in samples),
                "completion_p95_ms": _p95([elapsed for elapsed, _, _ in samples]),
                "ack_samples": len(ack_times),
                "ack_p95_ms": _p95(ack_times),
            }
        return commands
