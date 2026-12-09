import math
import numpy as np
from typing import List, Dict

class SanityChecker:
    """محرك فحص السلامة التشغيلية الحتمي (Stage 0)"""
    def __init__(self):
        self.last_timestamp = 0.0
        self.processed_ticks = 0
        self.latencies: List[float] = []

    def verify_tick_mechanics(self, timestamp: float, bid_vol: float, ask_vol: float):
        try:
            timestamp = float(timestamp)
            bid_volume = float(bid_vol)
            ask_volume = float(ask_vol)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("tick timestamp and volumes must be finite") from exc
        if not all(math.isfinite(value) for value in (timestamp, bid_volume, ask_volume)):
            raise ValueError("tick timestamp and volumes must be finite")
        if timestamp < self.last_timestamp:
            raise ValueError(
                f"tick timestamp regressed: {timestamp} < {self.last_timestamp}"
            )
        if bid_volume < 0 or ask_volume < 0:
            raise ValueError("tick bid/ask volumes must be non-negative")

        self.last_timestamp = timestamp
        self.processed_ticks += 1

    def monitor_performance(self, start_perf: float, end_perf: float):
        try:
            start = float(start_perf)
            end = float(end_perf)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("performance timestamps must be finite") from exc
        if not math.isfinite(start) or not math.isfinite(end) or end < start:
            raise ValueError("performance timestamps must be finite and ordered")
        latency_ms = (end - start) * 1000.0
        if not math.isfinite(latency_ms):
            raise ValueError("performance latency overflowed")
        self.latencies.append(latency_ms)
