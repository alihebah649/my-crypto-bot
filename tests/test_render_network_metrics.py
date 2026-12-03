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
    struct.pack_into("=I", raw, 136, 1500)  # all TCP segments sent
    struct.pack_into("=I", raw, 140, 1200)  # all TCP segments received
    struct.pack_into("=I", raw, 152, 1100)  # received data segments
    struct.pack_into("=I", raw, 156, 300)   # sent data segments

    parsed = network_metrics._parse_tcp_info(bytes(raw))

    assert parsed == {
        "bytes_sent": 12400,
        "bytes_acked": 12345,
        "bytes_received": 67890,
        "segments_out": 1500,
        "segments_in": 1200,
        "data_segments_in": 1100,
        "data_segments_out": 300,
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


def test_tcp_segment_deltas_separate_non_data_segments_by_destination(monkeypatch):
    monkeypatch.setattr(network_metrics, "_TCP_LAST", {})
    monkeypatch.setattr(network_metrics, "_TCP_TOTALS", {})
    monkeypatch.setattr(network_metrics, "_TCP_SEGMENT_TOTALS", {})

    first = {
        "inode": 7,
        "local_ip": "10.0.0.2",
        "local_port": 42000,
        "remote_ip": "8.8.8.8",
        "remote_port": 443,
        "destination": "market.example.test",
        "scope": "PUBLIC",
        "bytes_sent": 100,
        "bytes_acked": 100,
        "bytes_received": 1000,
        "segments_out": 12,
        "segments_in": 100,
        "data_segments_out": 2,
        "data_segments_in": 80,
    }
    second = {
        **first,
        "bytes_sent": 150,
        "bytes_acked": 150,
        "bytes_received": 1600,
        "segments_out": 30,
        "segments_in": 180,
        "data_segments_out": 3,
        "data_segments_in": 145,
    }

    network_metrics._accumulate_tcp([first])
    result = network_metrics._accumulate_tcp([second])

    totals = result["segment_totals_by_destination_since_first_sample"]["market.example.test"]
    assert totals == {
        "segments_out": 30,
        "segments_in": 180,
        "data_segments_out": 3,
        "data_segments_in": 145,
        "non_data_segments_out": 27,
        "non_data_segments_in": 35,
    }
    assert result["active_connections"][0]["socket_non_data_segments_out_lifetime"] == 27


def test_dns_resolution_maps_peer_to_hostname_without_retaining_urls():
    address = "8.8.8.8"
    hostname = "market-relay.example.test"
    network_metrics.record_dns_resolution(
        hostname,
        443,
        [(network_metrics.socket.AF_INET, 1, 6, "", (address, 443))],
    )

    label, scope = network_metrics._destination_label(address, 443)

    assert label == hostname
    assert scope == "PUBLIC"


def test_database_destination_is_role_label_not_hostname_or_credentials(monkeypatch):
    monkeypatch.setenv(
        "PAPER_EVIDENCE_DATABASE_URL",
        "postgresql://safe_user:never-log-this@db.example.test:5432/app?sslmode=require",
    )

    label, _scope = network_metrics._destination_label("8.8.8.8", 5432)

    assert label == "POSTGRES_DATABASE"
    assert "never-log-this" not in json.dumps(network_metrics.snapshot())
