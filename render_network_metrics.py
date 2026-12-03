"""Read-only Linux network counters for Render egress attribution.

This module performs no network I/O. It samples /proc/net/dev and TCP_INFO
from already-open sockets so application payload estimates can be compared
with the container's real network counters. It never reads socket contents,
URLs, database credentials, or HTTP bodies.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import struct
import threading
import time
from typing import Any, Iterable
from urllib.parse import urlparse


_LOCK = threading.RLock()
_STARTED_AT = time.time()
_DNS_HOSTS: dict[tuple[str, int], set[str]] = {}
_TCP_LAST: dict[tuple[int, str, int, str, int], dict[str, Any]] = {}
_TCP_TOTALS: dict[str, dict[str, int]] = {}
_TCP_SEGMENT_TOTALS: dict[str, dict[str, int]] = {}
_INTERFACE_LAST = None
_INTERFACE_TOTALS: dict[str, dict[str, int]] = {}


def _port_number(port: Any) -> int | None:
    try:
        return int(port)
    except (TypeError, ValueError):
        try:
            return int(socket.getservbyname(str(port), "tcp"))
        except (OSError, TypeError, ValueError):
            return None


def record_dns_resolution(host: Any, port: Any, results: Iterable[Any]) -> None:
    """Remember hostname-to-IP associations without retaining query details."""
    hostname = str(host or "").strip().lower().rstrip(".")
    if not hostname:
        return
    try:
        ipaddress.ip_address(hostname)
        return
    except ValueError:
        pass
    port_value = _port_number(port)
    if port_value is None:
        return

    resolved: set[str] = set()
    try:
        for item in results:
            if not isinstance(item, (tuple, list)) or len(item) < 5:
                continue
            family = item[0]
            sockaddr = item[4]
            if family not in {socket.AF_INET, socket.AF_INET6}:
                continue
            if not isinstance(sockaddr, (tuple, list)) or not sockaddr:
                continue
            address = str(sockaddr[0]).split("%", 1)[0]
            try:
                ipaddress.ip_address(address)
            except ValueError:
                continue
            resolved.add(address)
    except Exception:
        return

    if not resolved:
        return
    with _LOCK:
        for address in resolved:
            key = (address, port_value)
            hosts = _DNS_HOSTS.setdefault(key, set())
            hosts.add(hostname)
            if len(hosts) > 4:
                hosts.pop()
        while len(_DNS_HOSTS) > 256:
            _DNS_HOSTS.pop(next(iter(_DNS_HOSTS)))


def _database_port() -> int | None:
    raw = os.getenv("PAPER_EVIDENCE_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not raw:
        return None
    try:
        parsed = urlparse(str(raw))
        return int(parsed.port or 5432) if parsed.hostname else None
    except (TypeError, ValueError):
        return None


def _address_scope(address: str) -> str:
    try:
        parsed = ipaddress.ip_address(str(address).split("%", 1)[0])
    except ValueError:
        return "UNKNOWN"
    if parsed.is_loopback:
        return "LOOPBACK"
    if parsed.is_global:
        return "PUBLIC"
    if parsed.is_private or parsed.is_link_local:
        return "PRIVATE"
    return "NON_PUBLIC"


def _destination_label(address: str, port: int) -> tuple[str, str]:
    scope = _address_scope(address)
    if scope == "PUBLIC" and _database_port() == int(port):
        # Deliberately return a role label rather than the database hostname
        # or any part of its connection string.
        return "POSTGRES_DATABASE", scope
    with _LOCK:
        candidates = sorted(_DNS_HOSTS.get((str(address), int(port)), set()))
    if candidates:
        return "|".join(candidates[:3]), scope
    if scope == "PUBLIC":
        return f"PUBLIC_TCP_PORT_{int(port)}", scope
    return f"{scope}_NETWORK", scope


def _parse_net_dev(contents: str) -> dict[str, dict[str, int]]:
    """Parse Linux /proc/net/dev counters. RX bytes are column 0; TX bytes 8."""
    result: dict[str, dict[str, int]] = {}
    lines = str(contents or "").splitlines()
    for line in lines[2:]:
        if ":" not in line:
            continue
        name, raw_values = line.split(":", 1)
        values = raw_values.split()
        if len(values) < 9:
            continue
        try:
            numbers = [int(value) for value in values]
        except ValueError:
            continue
        result[name.strip()] = {
            "rx_bytes": numbers[0],
            "tx_bytes": numbers[8],
        }
    return result


def _read_net_dev() -> dict[str, dict[str, int]]:
    try:
        with open("/proc/net/dev", "r", encoding="ascii") as handle:
            return _parse_net_dev(handle.read())
    except (OSError, UnicodeError):
        return {}


# sitecustomize imports this module at interpreter startup, establishing an
# interface-counter baseline before the application begins its network work.
_INTERFACE_LAST = _read_net_dev() or None


def _parse_tcp_info(raw: bytes) -> dict[str, int] | None:
    """Read Linux tcp_info byte and segment counters from an open TCP socket."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 136:
        return None
    try:
        bytes_acked = int(struct.unpack_from("=Q", raw, 120)[0])
        bytes_received = int(struct.unpack_from("=Q", raw, 128)[0])
        # tcpi_bytes_sent was added to Linux tcp_info after bytes_acked. Older
        # kernels may return a shorter structure; acknowledged bytes are the
        # conservative fallback for those kernels.
        bytes_sent = (
            int(struct.unpack_from("=Q", raw, 200)[0])
            if len(raw) >= 208
            else bytes_acked
        )
        parsed = {
            "bytes_sent": max(0, bytes_sent),
            "bytes_acked": max(0, bytes_acked),
            "bytes_received": max(0, bytes_received),
        }
        # Linux appends fields to struct tcp_info. These segment counters are
        # present when the returned structure reaches 160 bytes:
        # tcpi_segs_out@136, tcpi_segs_in@140,
        # tcpi_data_segs_in@152, tcpi_data_segs_out@156.
        # Keeping them optional preserves compatibility with older kernels.
        if len(raw) >= 160:
            parsed.update({
                "segments_out": max(0, int(struct.unpack_from("=I", raw, 136)[0])),
                "segments_in": max(0, int(struct.unpack_from("=I", raw, 140)[0])),
                "data_segments_in": max(0, int(struct.unpack_from("=I", raw, 152)[0])),
                "data_segments_out": max(0, int(struct.unpack_from("=I", raw, 156)[0])),
            })
        return parsed
    except (struct.error, TypeError, ValueError):
        return None


def _read_active_tcp_connections() -> list[dict[str, Any]]:
    """Inspect current TCP file descriptors, including sockets opened by libpq."""
    if not hasattr(socket, "fromfd") or not hasattr(socket, "TCP_INFO"):
        return []
    try:
        fd_names = os.listdir("/proc/self/fd")
    except OSError:
        return []

    connections: list[dict[str, Any]] = []
    seen_inodes: set[int] = set()
    for fd_name in fd_names:
        try:
            fd = int(fd_name)
            target = os.readlink(f"/proc/self/fd/{fd_name}")
        except (OSError, TypeError, ValueError):
            continue
        if not target.startswith("socket:[") or not target.endswith("]"):
            continue
        try:
            inode = int(target[8:-1])
        except ValueError:
            continue
        if inode in seen_inodes:
            continue
        seen_inodes.add(inode)

        for family in (socket.AF_INET, socket.AF_INET6):
            duplicate = None
            try:
                duplicate = socket.fromfd(fd, family, socket.SOCK_STREAM)
                peer = duplicate.getpeername()
                if not isinstance(peer, tuple) or len(peer) < 2:
                    continue
                info_raw = duplicate.getsockopt(
                    socket.IPPROTO_TCP,
                    socket.TCP_INFO,
                    256,
                )
                info = _parse_tcp_info(info_raw)
                if info is None:
                    continue
                local = duplicate.getsockname()
                remote_ip = str(peer[0]).split("%", 1)[0]
                remote_port = int(peer[1])
                local_ip = str(local[0]).split("%", 1)[0] if isinstance(local, tuple) else ""
                local_port = int(local[1]) if isinstance(local, tuple) and len(local) > 1 else 0
                destination, scope = _destination_label(remote_ip, remote_port)
                connections.append({
                    "inode": inode,
                    "local_ip": local_ip,
                    "local_port": local_port,
                    "remote_ip": remote_ip,
                    "remote_port": remote_port,
                    "destination": destination,
                    "scope": scope,
                    **info,
                })
                break
            except (OSError, ValueError, TypeError):
                continue
            finally:
                if duplicate is not None:
                    try:
                        duplicate.close()
                    except OSError:
                        pass
    return connections


def _sample_interfaces() -> dict[str, Any]:
    global _INTERFACE_LAST
    current = _read_net_dev()
    if not current:
        return {"available": False, "source": "/proc/net/dev", "interfaces": {}}

    with _LOCK:
        if _INTERFACE_LAST is None:
            _INTERFACE_LAST = {
                name: dict(values) for name, values in current.items()
            }
        for name, values in current.items():
            previous = _INTERFACE_LAST.get(name, values)
            totals = _INTERFACE_TOTALS.setdefault(
                name, {"rx_bytes": 0, "tx_bytes": 0}
            )
            for field in ("rx_bytes", "tx_bytes"):
                now_value = int(values[field])
                previous_value = int(previous.get(field, now_value))
                delta = now_value - previous_value
                if delta < 0:
                    # Interface counters can reset when a container network
                    # namespace is recreated; treat the new value as a baseline.
                    delta = now_value
                totals[field] += delta
        _INTERFACE_LAST = {
            name: dict(values) for name, values in current.items()
        }
        interfaces = {
            name: dict(values) for name, values in _INTERFACE_TOTALS.items()
        }

    non_loopback_tx = sum(
        values["tx_bytes"]
        for name, values in interfaces.items()
        if name != "lo"
    )
    non_loopback_rx = sum(
        values["rx_bytes"]
        for name, values in interfaces.items()
        if name != "lo"
    )
    return {
        "available": True,
        "source": "/proc/net/dev",
        "scope": "network_namespace_since_module_start",
        "interfaces": interfaces,
        "non_loopback_tx_bytes_since_start": non_loopback_tx,
        "non_loopback_tx_mb_since_start": round(non_loopback_tx / 1_000_000, 4),
        "non_loopback_rx_bytes_since_start": non_loopback_rx,
        "non_loopback_rx_mb_since_start": round(non_loopback_rx / 1_000_000, 4),
    }


def _accumulate_tcp(connections: list[dict[str, Any]]) -> dict[str, Any]:
    sampled_at = time.time()
    with _LOCK:
        for value in _TCP_LAST.values():
            value["active"] = False

        active_rows: list[dict[str, Any]] = []
        for row in connections:
            key = (
                int(row["inode"]),
                str(row["local_ip"]),
                int(row["local_port"]),
                str(row["remote_ip"]),
                int(row["remote_port"]),
            )
            previous = _TCP_LAST.get(key)
            # A single procfs scan can race with socket close/open activity.
            # Treat a socket identity seen in the last 30 seconds as continuous;
            # counter rollback still detects descriptor/inode reuse.
            same_connection = (
                previous is not None
                and sampled_at - float(previous.get("last_seen_at", 0.0)) <= 30.0
            )
            current_sent = int(row["bytes_sent"])
            current_acked = int(row["bytes_acked"])
            current_received = int(row["bytes_received"])

            # TCP_INFO exposes both all-segment and data-segment counters.
            # Their difference is a count of non-data segments (mostly ACK and
            # control packets), not an exact byte estimate.
            segment_deltas: dict[str, int] = {}
            for field in (
                "segments_out",
                "segments_in",
                "data_segments_out",
                "data_segments_in",
            ):
                current_value = row.get(field)
                if current_value is None:
                    continue
                current_value = int(current_value)
                previous_value = (
                    previous.get(field) if same_connection and previous is not None else None
                )
                if previous_value is None or current_value < int(previous_value):
                    delta = current_value
                else:
                    delta = current_value - int(previous_value)
                segment_deltas[field] = max(0, delta)

            if same_connection:
                sent_delta = max(0, current_sent - int(previous.get("bytes_sent", 0)))
                acked_delta = max(0, current_acked - int(previous.get("bytes_acked", 0)))
                received_delta = max(
                    0, current_received - int(previous.get("bytes_received", 0))
                )
                if current_sent < int(previous.get("bytes_sent", 0)):
                    sent_delta = current_sent
                if current_acked < int(previous.get("bytes_acked", 0)):
                    acked_delta = current_acked
                if current_received < int(previous.get("bytes_received", 0)):
                    received_delta = current_received
            else:
                sent_delta = current_sent
                acked_delta = current_acked
                received_delta = current_received

            destination = str(row["destination"])
            totals = _TCP_TOTALS.setdefault(
                destination,
                {
                    "connections_seen": 0,
                    "bytes_sent": 0,
                    "bytes_acked": 0,
                    "bytes_received": 0,
                },
            )
            if not same_connection:
                totals["connections_seen"] += 1
            totals["bytes_sent"] += sent_delta
            totals["bytes_acked"] += acked_delta
            totals["bytes_received"] += received_delta

            if segment_deltas:
                segment_totals = _TCP_SEGMENT_TOTALS.setdefault(
                    destination,
                    {
                        "segments_out": 0,
                        "segments_in": 0,
                        "data_segments_out": 0,
                        "data_segments_in": 0,
                        "non_data_segments_out": 0,
                        "non_data_segments_in": 0,
                    },
                )
                for field, delta in segment_deltas.items():
                    segment_totals[field] += delta
                if {"segments_out", "data_segments_out"}.issubset(segment_deltas):
                    segment_totals["non_data_segments_out"] += max(
                        0,
                        segment_deltas["segments_out"] - segment_deltas["data_segments_out"],
                    )
                if {"segments_in", "data_segments_in"}.issubset(segment_deltas):
                    segment_totals["non_data_segments_in"] += max(
                        0,
                        segment_deltas["segments_in"] - segment_deltas["data_segments_in"],
                    )

            _TCP_LAST[key] = {
                "destination": destination,
                "bytes_sent": current_sent,
                "bytes_acked": current_acked,
                "bytes_received": current_received,
                **{
                    field: row.get(field)
                    for field in (
                        "segments_out",
                        "segments_in",
                        "data_segments_out",
                        "data_segments_in",
                    )
                },
                "active": True,
                "last_seen_at": sampled_at,
            }
            active_rows.append({
                "destination": destination,
                "scope": row["scope"],
                "remote_ip": row["remote_ip"],
                "remote_port": row["remote_port"],
                "local_port": row["local_port"],
                "socket_bytes_sent_lifetime": current_sent,
                "socket_bytes_acked_lifetime": current_acked,
                "socket_bytes_received_lifetime": current_received,
                "socket_segments_out_lifetime": row.get("segments_out"),
                "socket_data_segments_out_lifetime": row.get("data_segments_out"),
                "socket_non_data_segments_out_lifetime": (
                    max(0, int(row["segments_out"]) - int(row["data_segments_out"]))
                    if row.get("segments_out") is not None
                    and row.get("data_segments_out") is not None
                    else None
                ),
            })

        if len(_TCP_LAST) > 512:
            inactive = [
                (key, value)
                for key, value in _TCP_LAST.items()
                if not value.get("active")
            ]
            inactive.sort(key=lambda item: float(item[1].get("last_seen_at", 0.0)))
            for key, _ in inactive[: max(0, len(_TCP_LAST) - 384)]:
                _TCP_LAST.pop(key, None)

        totals_out = {
            key: dict(value)
            for key, value in sorted(
                _TCP_TOTALS.items(),
                key=lambda item: item[1]["bytes_sent"],
                reverse=True,
            )[:20]
        }
        active_rows.sort(
            key=lambda item: item["socket_bytes_sent_lifetime"],
            reverse=True,
        )
        segment_totals_out = {
            key: dict(value)
            for key, value in sorted(
                _TCP_SEGMENT_TOTALS.items(),
                key=lambda item: item[1]["non_data_segments_out"],
                reverse=True,
            )[:20]
        }
        return {
            "sampled_active_connection_count": len(connections),
            "tcp_info_available": True,
            "payload_totals_by_destination_since_first_sample": totals_out,
            "segment_totals_by_destination_since_first_sample": segment_totals_out,
            "active_connections": active_rows[:20],
            "tracked_socket_identities": len(_TCP_LAST),
        }


def snapshot() -> dict[str, Any]:
    """Return OS-level TX/RX counters and per-destination TCP payload counters."""
    interfaces = _sample_interfaces()
    try:
        active_connections = _read_active_tcp_connections()
        tcp = _accumulate_tcp(active_connections)
        tcp_available = True
    except Exception as exc:
        tcp = {
            "tcp_info_available": False,
            "error": type(exc).__name__,
        }
        tcp_available = False

    return {
        "available": bool(interfaces.get("available") or tcp_available),
        "sampled_at": time.time(),
        "uptime_seconds": round(max(0.0, time.time() - _STARTED_AT), 1),
        "network_interfaces": interfaces,
        "tcp_connections": tcp,
        "measurement_notes": [
            "Network-interface counters include all traffic in the container network namespace, including private and loopback traffic; Render may exclude some categories.",
            "TCP_INFO payload counters include bytes sent/acked/received on active TCP sockets sampled by health requests; short-lived sockets between samples can be missed.",
            "TCP_INFO payload byte counters exclude IP/TCP headers and TCP acknowledgments; interface TX includes packet overhead.",
            "TCP_INFO segment counters separate data segments from non-data segments, which are mostly ACK/control packets; segment counts are not exact byte counts.",
            "Short-lived sockets between health samples can still be missed by TCP_INFO attribution.",
            "Database peers are labelled POSTGRES_DATABASE without exposing the connection hostname or credentials.",
        ],
    }


__all__ = ["record_dns_resolution", "snapshot"]
