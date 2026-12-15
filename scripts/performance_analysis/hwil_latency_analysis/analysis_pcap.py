"""Decode fixed-layout PCAP inputs and analyze V2X message latency."""

import logging
import re
import shutil
from pathlib import Path

import decoder_helper
import pcap_decoder
from log_parser import (
    calculate_latency,
    read_log_entries,
)
from plots_and_summaries import (
    create_plots_and_report,
)

MAX_LATENCY_MS = 200.0
ROLLING_WINDOW = 20

ENDPOINTS = (
    "dut_1",
    "proxy_1",
    "proxy_2",
    "dut_2",
    "v2xhub_1",
    "v2xhub_2",
)

CAPTURE_DIRECTIONS = ("tx", "rx")

# Traffic directions between the two DUTs
DUT1_TO_DUT2 = "dut1-to-dut2"
DUT2_TO_DUT1 = "dut2-to-dut1"
DIRECTIONS = (DUT1_TO_DUT2, DUT2_TO_DUT1)

# (tx, rx) hops along the path of traffic sent by dut_1 to dut_2
FORWARD_HOPS = (
    ("dut_1", "proxy_1"),
    ("proxy_1", "v2xhub_1"),
    ("v2xhub_2", "proxy_2"),
    ("proxy_2", "dut_2"),
    ("dut_1", "dut_2"),
)

HOPS = {
    DUT1_TO_DUT2: FORWARD_HOPS,
    DUT2_TO_DUT1: tuple((rx, tx) for tx, rx in FORWARD_HOPS),
}


def filename_has_direction(path: Path, direction: str) -> bool:
    """Check whether a PCAP filename ends with TX or RX."""
    return path.stem.lower().endswith(direction)


def filename_has_endpoint_prefix(path: Path, endpoint: str, direction: str) -> bool:
    """Check whether a PCAP filename starts with the endpoint and direction.

    Matches names such as dut1_tx_20261002_153255.pcap, dut_1_tx.pcap or
    proxy-1-rx_2.pcap for endpoint dut_1/proxy_1.
    """
    endpoint_type, number = endpoint.rsplit("_", maxsplit=1)
    pattern = rf"{re.escape(endpoint_type)}[_-]?{number}[_-]{direction}(?:[_.-]|$)"
    return re.match(pattern, path.name.lower()) is not None


def get_pcap_root(input_dir: Path) -> Path | None:
    """Return the directory holding a run's PCAPs: pcap/ if present, else the run directory."""
    pcap_root = input_dir / "pcap"
    if pcap_root.is_dir():
        return pcap_root
    if any(path.suffix.lower() == ".pcap" for path in input_dir.iterdir() if path.is_file()):
        return input_dir
    return None


def get_pcap(
    pcap_root: Path,
    endpoint: str,
    direction: str,
) -> Path | None:
    """Find a PCAP in an endpoint directory or by filename prefix in the PCAP root."""
    endpoint_directory = pcap_root / endpoint
    candidates: list[Path] = []

    # Files in the endpoint directory whose name ends with the direction or
    # starts with the endpoint and direction
    if endpoint_directory.is_dir():
        candidates += [
            path
            for path in endpoint_directory.iterdir()
            if filename_has_direction(path, direction)
            or filename_has_endpoint_prefix(path, endpoint, direction)
        ]

    # Files in the PCAP root whose name starts with the endpoint and direction
    candidates += [
        path
        for path in pcap_root.iterdir()
        if filename_has_endpoint_prefix(path, endpoint, direction)
    ]

    matches = sorted(
        (
            path.resolve()
            for path in candidates
            if path.is_file() and path.suffix.lower() == ".pcap"
        ),
        key=lambda path: path.name.lower(),
    )

    if not matches:
        logging.info(
            "No %s PCAP found for %s",
            direction.upper(),
            endpoint,
        )
        return None

    # Multiple matching files make it unclear which capture should be used.
    if len(matches) > 1:
        filenames = ", ".join(path.name for path in matches)
        raise ValueError(
            f"Multiple {direction.upper()} PCAP files found for {endpoint}: {filenames}"
        )

    return matches[0]


def get_pcaps(pcap_root: Path) -> dict[str, Path]:
    """Find all available transmit and recieve pcaps."""
    pcap_files: dict[str, Path] = {}

    # Iterate over tx and rx for all endpoints
    for endpoint in ENDPOINTS:
        for direction in CAPTURE_DIRECTIONS:
            path = get_pcap(
                pcap_root=pcap_root,
                endpoint=endpoint,
                direction=direction,
            )

            if path is None:
                continue

            name = f"{endpoint}_{direction}"
            # Link file name and file path in a dictionary
            pcap_files[name] = path

            logging.info(
                "Found %s PCAP: %s",
                name,
                path,
            )

    return pcap_files


def decode_pcap(
    pcap_name: str,
    pcap_path: Path,
    decoded_root: Path,
) -> Path | None:
    """Decode one PCAP into its own output directory.

    Returns None when the capture contains no packets.
    """
    output_directory = decoded_root / pcap_name

    # Check whether the PCAP contains at least one packet.
    capture_info = decoder_helper.pyshark.FileCapture(
        str(pcap_path),
        keep_packets=False,
    )
    try:
        first_packet = next(iter(capture_info), None)
    finally:
        capture_info.close()

    if first_packet is None:
        logging.warning(
            "%s contains no packets; skipping decode",
            pcap_name,
        )
        return None

    decoded_log = output_directory / decoder_helper.formatFileName(str(pcap_path))

    # Remove the previous output so every PCAP is decoded from scratch.
    if output_directory.exists():
        shutil.rmtree(output_directory)

    output_directory.mkdir(parents=True)

    logging.info("Decoding %s", pcap_name)

    # Capture names end in _tx or _rx: keep only frames sent / received by the host.
    direction = pcap_name.rsplit("_", 1)[-1]
    pcap_decoder.decode_pcap(pcap_path, output_directory, direction=direction)

    return decoded_log.resolve()


def analyze_direction(
    tx_endpoint: str,
    rx_endpoint: str,
    decoded_logs: dict[str, Path],
    results_dir: Path,
    run_name: str,
) -> Path | None:
    """Match TX and RX messages and save a latency report."""
    tx_capture_name = f"{tx_endpoint}_tx"
    rx_capture_name = f"{rx_endpoint}_rx"

    # A direction needs both the sender's TX and the receiver's RX pcap.
    if tx_capture_name not in decoded_logs or rx_capture_name not in decoded_logs:
        logging.info(
            "Skipping %s -> %s because %s or %s is missing",
            tx_endpoint,
            rx_endpoint,
            tx_capture_name,
            rx_capture_name,
        )
        return None

    logging.info("Analyzing %s -> %s", tx_endpoint, rx_endpoint)

    tx_entries = read_log_entries(decoded_logs[tx_capture_name])
    rx_entries = read_log_entries(decoded_logs[rx_capture_name])
    
    logging.info(
        "Loaded %d TX messages and %d RX messages",
        len(tx_entries),
        len(rx_entries),
    )

    latency_data = calculate_latency(
        tx_entries,
        rx_entries,
    )

    if latency_data.empty:
        logging.warning(
            "No matching messages found for %s -> %s",
            tx_endpoint,
            rx_endpoint,
        )
        return None

    direction_name = f"{tx_endpoint}_to_{rx_endpoint}"
    report_directory = results_dir / "pcap" / direction_name

    # Generate timeseries, cdf and histogram for latency data. Also a summary of statistics and success status
    report_summary = create_plots_and_report(
        latency_data,
        report_directory,
        message_type=f"{tx_endpoint}->{rx_endpoint}",
        run_name=run_name,
        max_latency_ms=MAX_LATENCY_MS,
        rolling_window=ROLLING_WINDOW,
    )

    logging.info(
        "%s -> %s: %d samples, median %.2f ms, p95 %.2f ms",
        tx_endpoint,
        rx_endpoint,
        report_summary["samples"],
        report_summary["median_ms"],
        report_summary["p95_ms"],
    )

    return report_directory.resolve()


def run_pcap_analysis(
    input_dir: Path,
    results_dir: Path,
    directions: tuple[str, ...] = DIRECTIONS,
) -> int:
    """Decode and analyze the available PCAP hops for the given traffic directions."""
    pcap_root = get_pcap_root(input_dir)

    if pcap_root is None:
        logging.info(
            "Skipping PCAP analysis because no PCAP files were found",
        )
        return 0

    try:
        captures = get_pcaps(pcap_root)

        if not captures:
            logging.info(
                "No supported PCAP files found in %s",
                pcap_root,
            )
            return 0

        # Decoded logs are raw text files with JSON formatted stringes of message data
        # They are always outputted and are whats processed for the actual analysis
        decoded_root = results_dir / "decoded"
        decoded_logs: dict[str, Path] = {}
        analysis_failed = False

        for capture_name, capture_path in sorted(captures.items()):
            # Process one log at a time, mark a failure but dont stop analysis
            try:
                decoded_log = decode_pcap(
                    pcap_name=capture_name,
                    pcap_path=capture_path,
                    decoded_root=decoded_root,
                )

                if decoded_log is not None:
                    decoded_logs[capture_name] = decoded_log

            except Exception:
                logging.exception(
                    "Failed to decode %s",
                    capture_name,
                )
                analysis_failed = True

        report_count = 0

        for direction in directions:
            for tx_endpoint, rx_endpoint in HOPS[direction]:
                try:
                    report_directory = analyze_direction(
                        tx_endpoint=tx_endpoint,
                        rx_endpoint=rx_endpoint,
                        decoded_logs=decoded_logs,
                        results_dir=results_dir,
                        run_name=input_dir.name,
                    )

                    if report_directory is not None:
                        report_count += 1
                except Exception:
                    # Keep processing so one failure does not block other reports.
                    logging.exception(
                        "Failed to analyze %s -> %s",
                        tx_endpoint,
                        rx_endpoint,
                    )
                    analysis_failed = True

        if report_count == 0:
            logging.info(
                "No complete PCAP directions were available for run",
            )
        else:
            logging.info(
                "Generated %d PCAP report(s) for run %s",
                report_count,
                input_dir.name,
            )

        return 1 if analysis_failed else 0

    except Exception:
        logging.exception(
            "PCAP analysis failed for run %s",
            input_dir.name,
        )
        return 1
