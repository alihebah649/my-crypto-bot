import json
import math
import numpy as np
from typing import List, Dict

class StrictValidationEngine:
    """محرك التحقق الصارم ومصنف استنزاف الأرباح (V18.8 Strict Gatekeeper)"""
    def __init__(self, latency_limit_ms: float = 10.0):
        try:
            normalized_limit = float(latency_limit_ms)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("latency_limit_ms must be finite and positive") from exc
        if not math.isfinite(normalized_limit) or normalized_limit <= 0:
            raise ValueError("latency_limit_ms must be finite and positive")
        self.latency_limit_ms = normalized_limit
        self.loss_attribution_categories = [
            "SLIPPAGE", "FEES", "LOW_LIQUIDITY", "LOW_CONFIDENCE", 
            "REGIME_DRIFT", "LATENCY", "WIDE_SPREAD", "EXCHANGE_REJECTION", 
            "EARLY_EXIT", "UNKNOWN"
        ]

    def verify_operational_gate(self, audit_records: List[dict], telemetry_latencies: List[float], exceptions_count: int) -> Dict:
        stability_pass = isinstance(exceptions_count, int) and exceptions_count == 0
        valid_latencies = True
        normalized_latencies = []
        for raw_latency in telemetry_latencies:
            try:
                latency = float(raw_latency)
            except (TypeError, ValueError, OverflowError):
                valid_latencies = False
                break
            if not math.isfinite(latency) or latency < 0:
                valid_latencies = False
                break
            normalized_latencies.append(latency)
        p99_latency = (
            float(np.percentile(normalized_latencies, 99))
            if normalized_latencies and valid_latencies
            else float("inf")
        )
        performance_pass = valid_latencies and math.isfinite(p99_latency) and p99_latency <= self.latency_limit_ms
        
        execution_compliance = True
        if not isinstance(audit_records, list) or any(not isinstance(record, dict) for record in audit_records):
            execution_compliance = False
            audit_records = []
        for r in audit_records:
            if r.get("eligibility_status") == "DENY" and r.get("execution_style") != "NONE":
                execution_compliance = False
                break
                
        records_intact = len(audit_records) > 0 and all("signal_id" in r for r in audit_records)
        operational_success = stability_pass and performance_pass and execution_compliance and records_intact

        return {
            "validation_passed": operational_success,
            "gate_results": {
                "zero_exceptions": stability_pass,
                "p99_under_limit": performance_pass,
                "execution_compliance": execution_compliance,
                "records_integrity": records_intact
            },
            "metrics": {
                "p99_latency_ms": p99_latency,
                "total_records_audited": len(audit_records)
            }
        }

    def generate_lost_edge_report(self, audit_records: List[dict]) -> Dict[str, int]:
        lost_edge_counters = {category: 0 for category in self.loss_attribution_categories}
        executed_losses = [r for r in audit_records if r.get("eligibility_status") == "ALLOW" and r.get("final_pnl", 0) < 0]
        
        for record in executed_losses:
            attribution = record.get("loss_attribution", "UNKNOWN").upper()
            if attribution in lost_edge_counters:
                lost_edge_counters[attribution] += 1
            else:
                lost_edge_counters["UNKNOWN"] += 1
                
        return dict(sorted(lost_edge_counters.items(), key=lambda item: item[1], reverse=True))
