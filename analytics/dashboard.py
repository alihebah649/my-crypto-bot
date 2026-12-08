import math
import numpy as np
from typing import List, Dict

class EvidenceDashboard:
    """لوحة قياس الأدلة واستخراج الميزة الإحصائية"""
    def __init__(self, audit_records: List[dict]):
        if not isinstance(audit_records, list) or any(not isinstance(row, dict) for row in audit_records):
            raise TypeError("audit_records must be a list of dictionaries")
        self.records = audit_records

    def generate_comprehensive_report(self) -> Dict:
        executed = [r for r in self.records if r.get("eligibility_status") == "ALLOW" and r.get("result_status") in ["WIN", "LOSS"]]
        rejected = [r for r in self.records if r.get("eligibility_status") == "DENY"]
        
        if not executed:
            return {"edge_detected": False, "reason": "No executed trades found in the log."}

        normalized_executed = []
        for record in executed:
            try:
                pnl = float(record.get("final_pnl", 0.0) or 0.0)
                fees = float(record.get("fees_paid", 0.0) or 0.0)
            except (TypeError, ValueError, OverflowError):
                return {"edge_detected": False, "status": "REJECTED_INVALID_EVIDENCE", "reason": "Non-numeric trade result"}
            if not math.isfinite(pnl) or not math.isfinite(fees) or fees < 0:
                return {"edge_detected": False, "status": "REJECTED_INVALID_EVIDENCE", "reason": "Non-finite trade result or invalid fees"}
            normalized_executed.append((pnl, fees))

        total_gross_profit = sum(pnl for pnl, _ in normalized_executed if pnl > 0)
        total_gross_loss = sum(abs(pnl) for pnl, _ in normalized_executed if pnl <= 0)
        total_fees = sum(fees for _, fees in normalized_executed)
        net_pnl = total_gross_profit - total_gross_loss - total_fees
        if not all(math.isfinite(value) for value in (
            total_gross_profit, total_gross_loss, total_fees, net_pnl
        )):
            return {"edge_detected": False, "status": "REJECTED_INVALID_EVIDENCE", "reason": "Evidence aggregation overflowed"}
        
        win_rate = sum(1 for pnl, _ in normalized_executed if pnl > 0) / len(normalized_executed)
        profit_factor = total_gross_profit / (total_gross_loss + total_fees + 1e-8)
        expectancy = net_pnl / len(executed)
        
        valid_rejects = 0
        for record in rejected:
            try:
                opportunity_cost = float(record.get("opportunity_cost", 0.0) or 0.0)
            except (TypeError, ValueError, OverflowError):
                return {"edge_detected": False, "status": "REJECTED_INVALID_EVIDENCE", "reason": "Invalid rejection opportunity cost"}
            if not math.isfinite(opportunity_cost):
                return {"edge_detected": False, "status": "REJECTED_INVALID_EVIDENCE", "reason": "Non-finite rejection opportunity cost"}
            if opportunity_cost <= 0:
                valid_rejects += 1
        reject_precision = (valid_rejects / len(rejected)) * 100 if rejected else 100.0

        return {
            "edge_detected": net_pnl > 0 and profit_factor > 1.1,
            "metrics": {
                "net_pnl": net_pnl,
                "win_rate_pct": win_rate * 100,
                "profit_factor": profit_factor,
                "expectancy_per_trade": expectancy
            },
            "gatekeeper_efficiency": {
                "reject_rate_pct": (len(rejected) / len(self.records)) * 100,
                "reject_precision_pct": reject_precision
            }
        }

class FilterEfficiencyAnalyzer:
    """محلل كفاءة جينات الفلاتر لوقف النزيف"""
    def __init__(self, records: List[dict]):
        if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
            raise TypeError("records must be a list of dictionaries")
        self.records = records

    def generate_filter_blockage_report(self) -> Dict:
        rejected_signals = [r for r in self.records if r.get("eligibility_status") == "DENY"]
        if not rejected_signals:
            return {"status": "No rejected signals."}

        filter_fail_counts = {}
        for r in rejected_signals:
            filters = r.get("filters_passed", {})
            if not isinstance(filters, dict) or any(not isinstance(passed, bool) for passed in filters.values()):
                return {"status": "REJECTED_INVALID_FILTER_EVIDENCE"}
            for filter_name, passed in filters.items():
                if not passed:
                    filter_fail_counts[filter_name] = filter_fail_counts.get(filter_name, 0) + 1

        return {
            "total_rejected_signals": len(rejected_signals),
            "rejection_triggers": filter_fail_counts
        }
