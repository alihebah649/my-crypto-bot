from __future__ import annotations

import json
import struct

import render_network_metrics as network_metrics


def test_proc_net_dev_parser_separates_rx_and_tx_bytes():
    fields = [100, 1, 0, 0, 0, 0, 0, 0, 900, 2, 0, 0, 0, 0, 0, 0]
    sample = (
        "Inter-| Receive | Transmit\n"
        " face |bytes packets|bytes packets\n"
        f"  eth0: {' '.join(str(value) for value in fields)}\n"
        f"    lo: {' '.join(str(value) for value in fields)}\n"
    )

    parsed = network_metrics._parse_net_dev(sample)

    assert parsed["eth0"] == {"rx_bytes": 100, "tx_bytes": 900}
    assert parsed["lo"] == {"rx_bytes": 100, "tx_bytes": 900}


def test_tcp_info_parser_reads_sent_acked_and_received_payload_counters():
    raw = bytearray(256)
    struct.pack_into("=Q", raw, 120, 12345)
    struct.pack_into("=Q", raw, 128, 67890)
    struct.pack_into("=Q", raw, 200, 12400)

    parsed = network_metrics._parse_tcp_info(bytes(raw))

    assert parsed == {
        "bytes_sent": 12400,
        "bytes_acked": 12345,
        "bytes_received": 67890,
    }


def test_tcp_info_parser_uses_acked_bytes_on_older_kernel_layout():
    raw = bytearray(136)
    struct.pack_into("=Q", raw, 120, 123)
    struct.pack_into("=Q", raw, 128, 456)

    parsed = network_metrics._parse_tcp_info(bytes(raw))

    assert parsed == {
        "bytes_sent": 123,
        "bytes_acked": 123,
        "bytes_received": 456,
    }


def test_dns_resolution_maps_peer_to_hostname_without_retaining_urls():
    address = "198.51.100.77"
    hostname = "market-relay.example.test"
    network_metrics.record_dns_resolution(
        hostname,
        443,
        [(network_metrics.socket.AF_INET, 1, 6, "", (address, 443))],
    )

    label, scope = network_metrics._destination_label(address, 443)

    assert label == hostname
    assert scope == "NON_PUBLIC"


def test_database_destination_is_role_label_not_hostname_or_credentials(monkeypatch):
    monkeypatch.setenv(
        "PAPER_EVIDENCE_DATABASE_URL",
        "postgresql://safe_user:never-log-this@db.example.test:5432/app?sslmode=require",
    )

    label, _scope = network_metrics._destination_label("8.8.8.8", 5432)

    assert label == "POSTGRES_DATABASE"
    assert "never-log-this" not in json.dumps(network_metrics.snapshot())
