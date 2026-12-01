"""Measure per-message latency along a chain of PCAP captures by matching 1609.2 signatures."""

import logging
import sys
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from analysis_pcap import DIRECTIONS, DUT1_TO_DUT2, DUT2_TO_DUT1, get_pcap, get_pcap_root
from pcap_frames import Address, FrameInfo, parse_frame, read_pcap
from plots_and_summaries import (
    CHAIN_STAGE_COLORS,
    LATENCY_COLUMN,
    TX_TIMESTAMP_COLUMN,
    calculate_statistics,
    plot_chain_e2e_histogram,
    plot_chain_per_message,
    plot_chain_stage_boxplot,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from e2e_utils.spdu_utils import locate_spdu, signature_key, spdu_bytes  # noqa: E402

STAGE_LABELS = {
    "dut_1_tx": "DUT1 tx",
    "proxy_1_rx": "Proxy1 rx",
    "proxy_2_tx": "Proxy2 tx",
    "dut_2_rx": "DUT2 rx",
    "dut_2_tx": "DUT2 tx",
    "proxy_2_rx": "Proxy2 rx",
    "proxy_1_tx": "Proxy1 tx",
    "dut_1_rx": "DUT1 rx",
}
ANOMALY_EXAMPLES = 3

Keep = Callable[[FrameInfo], bool]


@dataclass(frozen=True)
class Chain:
    """Captures followed by an SPDU from one DUT to the other.

    stages: (sending DUT tx, near proxy rx, far proxy tx, receiving DUT rx).
    The *_filter fields name the ChainFilters overrides for the sending DUT's
    destination, the near proxy's source and the receiving DUT's source.
    """

    name: str
    stages: tuple[str, str, str, str]
    dst_filter: str
    proxy_src_filter: str
    dut_src_filter: str

    @property
    def reference(self) -> str:
        return self.stages[0]

    @property
    def downstream(self) -> tuple[str, ...]:
        return self.stages[1:]

    @property
    def output_subdir(self) -> Path:
        return Path("pcap") / f"full_chain_{self.name}"

    @property
    def colors(self) -> dict[str, str]:
        """Fixed colour per downstream stage, so it does not change when stages are missing."""
        return dict(zip(self.downstream, CHAIN_STAGE_COLORS))


CHAINS = {
    DUT1_TO_DUT2: Chain("dut_1_to_dut_2", ("dut_1_tx", "proxy_1_rx", "proxy_2_tx", "dut_2_rx"),
                        dst_filter="dut1_dst", proxy_src_filter="proxy1_src",
                        dut_src_filter="dut2_src"),
    DUT2_TO_DUT1: Chain("dut_2_to_dut_1", ("dut_2_tx", "proxy_2_rx", "proxy_1_tx", "dut_1_rx"),
                        dst_filter="dut2_dst", proxy_src_filter="proxy2_src",
                        dut_src_filter="dut1_src"),
}


@dataclass
class ChainFilters:
    """Address overrides for the per-stage frame filters; None keeps the default."""

    dut1_dst: set[Address] | None = None
    proxy1_src: set[Address] | None = None
    dut2_src: set[Address] | None = None
    dut2_dst: set[Address] | None = None
    proxy2_src: set[Address] | None = None
    dut1_src: set[Address] | None = None


def endpoint_of(stage: str) -> str:
    """Return the endpoint of a capture name, e.g. dut_1 for dut_1_tx."""
    return stage.rsplit("_", 1)[0]


@dataclass(frozen=True)
class SpduRecord:
    """One captured copy of a signed SPDU; psid comes from the WSMP header (None if absent)."""

    timestamp: float
    spdu: str
    psid: int | None


def capture_sources(path: Path) -> set[Address]:
    """Return every source address of the payload-carrying frames in a capture."""
    sources: set[Address] = set()
    for _, frame, linktype in read_pcap(path):
        info = parse_frame(frame, linktype)
        if info.payload:
            sources |= info.src
    return sources


def derive_filters(
    chain: Chain,
    captures: dict[str, Path],
    overrides: ChainFilters,
) -> dict[str, tuple[Keep, str]]:
    """Build a frame filter and its description for each stage of a chain.

    Defaults: the sending DUT tx keeps outgoing frames (all frames if direction is
    unknown); the near proxy rx drops frames sourced by the far proxy tx sender (echo);
    the far proxy tx and receiving DUT rx keep all frames. Each override keeps only
    frames whose destination (sending DUT) or source matches it.
    """
    reference, near_rx, far_tx, far_rx = chain.stages
    dst = getattr(overrides, chain.dst_filter)
    proxy_src = getattr(overrides, chain.proxy_src_filter)
    dut_src = getattr(overrides, chain.dut_src_filter)
    filters: dict[str, tuple[Keep, str]] = {}

    if dst:
        filters[reference] = (lambda f, a=dst: not f.dst.isdisjoint(a),
                              f"dst in {_fmt_addresses(dst)}")
    else:
        filters[reference] = (lambda f: f.outgoing is not False, "outgoing frames")

    if proxy_src:
        filters[near_rx] = (lambda f, a=proxy_src: not f.src.isdisjoint(a),
                            f"src in {_fmt_addresses(proxy_src)}")
    elif far_tx in captures:
        try:
            excluded = capture_sources(captures[far_tx])
            filters[near_rx] = (lambda f, a=excluded: f.src.isdisjoint(a),
                                f"src not in {_fmt_addresses(excluded)}")
        except Exception:
            logging.exception("Could not read %s sources; keeping all %s frames", far_tx, near_rx)
            filters[near_rx] = (lambda f: True, "all frames")
    else:
        filters[near_rx] = (lambda f: True, "all frames")

    filters[far_tx] = (lambda f: True, "all frames")

    if dut_src:
        filters[far_rx] = (lambda f, a=dut_src: not f.src.isdisjoint(a),
                           f"src in {_fmt_addresses(dut_src)}")
    else:
        filters[far_rx] = (lambda f: True, "all frames")

    return filters


def _fmt_addresses(addresses: set[Address]) -> str:
    return "{" + ", ".join(sorted(map(str, addresses))) + "}"


def load_signed_spdus(path: Path, keep: Keep) -> tuple[dict[str, list[SpduRecord]], int]:
    """Read the signed SPDUs of the frames that pass `keep`, grouped by signature.

    SPDUs whose signature is not ECDSA NIST P-256 (x-only or compressed) are skipped
    and counted in a warning.

    Returns:
        (signature -> copies sorted by timestamp, number of frames dropped by `keep`).
    """
    by_signature: defaultdict[str, list[SpduRecord]] = defaultdict(list)
    n_dropped = 0
    n_unsupported = 0

    for timestamp, frame, linktype in read_pcap(path):
        info = parse_frame(frame, linktype)
        if not info.payload:
            continue
        if not keep(info):
            n_dropped += 1
            continue

        spdu_info = locate_spdu(info.payload)
        if not (spdu_info.anchored and spdu_info.is_signed):
            continue
        spdu = spdu_bytes(info.payload, spdu_info)
        signature = signature_key(spdu)
        if signature is None:
            n_unsupported += 1
            continue
        by_signature[signature].append(SpduRecord(timestamp, spdu.hex(), spdu_info.psid))

    if n_unsupported:
        logging.warning("%s: skipped %d signed SPDUs with an unsupported signature format",
                        path.name, n_unsupported)
    for copies in by_signature.values():
        copies.sort(key=lambda record: record.timestamp)
    return dict(by_signature), n_dropped


def find_anomalies(row: dict, reference: str, downstream: tuple[str, ...]) -> list[str]:
    """Return anomaly tags for one matched message.

    Tags: ``missing:<stage>`` (never captured), ``negative:<stage>`` (captured before
    the reference send), ``order:<a>><b>`` (captured before an earlier stage) and
    ``spdu_mismatch:<stage>`` (same signature, different SPDU bytes).
    """
    tags = []
    prev_stage, prev_t = reference, row[f"t_{reference}"]
    for stage in downstream:
        if f"t_{stage}" not in row:
            continue
        t = row[f"t_{stage}"]
        if t is None:
            tags.append(f"missing:{stage}")
            continue
        if t < row[f"t_{reference}"]:
            tags.append(f"negative:{stage}")
        elif t < prev_t:
            tags.append(f"order:{prev_stage}>{stage}")
        if row[f"spdu_{stage}"] != row["spdu_hex"]:
            tags.append(f"spdu_mismatch:{stage}")
        prev_stage, prev_t = stage, t
    return tags


def match_chain(stages: dict[str, dict[str, list[SpduRecord]]], chain: Chain) -> pd.DataFrame:
    """Match every reference signature to its earliest copy at each downstream stage.

    No ordering in time is assumed; time inconsistencies are reported by find_anomalies.

    Returns:
        One row per reference signature, sorted by reference send time, with columns
        signature, psid, spdu_hex, t_<stage>, lat_<stage>_ms, n_<stage> and anomalies.
    """
    reference = chain.reference
    downstream = tuple(stage for stage in chain.downstream if stage in stages)
    rows = []
    for signature, copies in stages[reference].items():
        sent = copies[0]
        row = {"signature": signature, "psid": sent.psid, "spdu_hex": sent.spdu,
               f"t_{reference}": sent.timestamp}
        for stage in downstream:
            first = stages[stage].get(signature, [None])[0]
            row[f"t_{stage}"] = first.timestamp if first else None
            row[f"lat_{stage}_ms"] = (first.timestamp - sent.timestamp) * 1000 if first else None
            row[f"spdu_{stage}"] = first.spdu if first else None
        for stage in (reference, *downstream):
            row[f"n_{stage}"] = len(stages[stage].get(signature, []))
        row["anomalies"] = ";".join(find_anomalies(row, reference, downstream))
        rows.append(row)

    if not rows:
        return pd.DataFrame()
    table = pd.DataFrame(rows).sort_values(f"t_{reference}", ignore_index=True)
    return table.drop(columns=[f"spdu_{stage}" for stage in downstream])


def anomaly_counts(table: pd.DataFrame) -> Counter:
    """Count anomaly tags across all rows."""
    return Counter(tag for tags in table["anomalies"] for tag in tags.split(";") if tag)


def summarize(table: pd.DataFrame, chain: Chain, run_name: str) -> pd.DataFrame:
    """Build one summary row per downstream stage with statistics and anomaly counts."""
    counts = anomaly_counts(table)
    reference = chain.reference
    summaries = []
    for stage in chain.downstream:
        column = f"lat_{stage}_ms"
        if column not in table:
            continue
        latency_data = pd.DataFrame({
            LATENCY_COLUMN: table[column],
            TX_TIMESTAMP_COLUMN: table[f"t_{reference}"] * 1000,
        }).dropna()
        route = f"{endpoint_of(reference)}->{endpoint_of(stage)}"

        if latency_data.empty:
            summary = {"message_type": route, "run_name": run_name, "samples": 0}
        else:
            summary = calculate_statistics(latency_data, message_type=route, run_name=run_name)

        summary.update({
            "sent": len(table),
            "missing": counts[f"missing:{stage}"],
            "negative": counts[f"negative:{stage}"],
            "out_of_order": sum(n for tag, n in counts.items()
                                if tag.startswith("order:") and tag.endswith(f">{stage}")),
            "spdu_mismatch": counts[f"spdu_mismatch:{stage}"],
        })
        summaries.append(summary)
    return pd.DataFrame(summaries)


def repeats_table(stages: dict[str, dict[str, list[SpduRecord]]], reference: str) -> pd.DataFrame:
    """List reference signatures captured more than once at any stage, with every timestamp."""
    rows = []
    for signature, sent in stages[reference].items():
        copies = {stage: stages[stage].get(signature, []) for stage in stages}
        if all(len(c) <= 1 for c in copies.values()):
            continue
        row = {"signature": signature, f"t_{reference}": sent[0].timestamp}
        row.update({f"n_{stage}": len(c) for stage, c in copies.items()})
        row.update({f"timestamps_{stage}": ";".join(f"{r.timestamp:.6f}" for r in c)
                    for stage, c in copies.items()})
        rows.append(row)
    if not rows:
        return pd.DataFrame(columns=["signature"])
    return pd.DataFrame(rows).sort_values(f"t_{reference}", ignore_index=True)


def log_anomalies(table: pd.DataFrame) -> None:
    """Log each anomaly tag's count with a few example signatures."""
    counts = anomaly_counts(table)
    if not counts:
        logging.info("No matching anomalies")
        return
    for tag, count in sorted(counts.items()):
        examples = table.loc[table["anomalies"].str.split(";").apply(lambda tags: tag in tags),
                             "signature"].head(ANOMALY_EXAMPLES)
        logging.warning("Anomaly %s: %d (e.g. %s)", tag, count,
                        ", ".join(s[:16] for s in examples))


def find_chain_captures(pcap_root: Path, chain: Chain) -> tuple[dict[str, Path], bool]:
    """Find the capture of each chain stage; a stage whose lookup fails is skipped.

    Returns:
        (stage -> capture path, whether any lookup failed).
    """
    captures: dict[str, Path] = {}
    failed = False
    for stage in chain.stages:
        endpoint, direction = stage.rsplit("_", 1)
        try:
            path = get_pcap(pcap_root, endpoint, direction)
        except Exception:
            logging.exception("Skipping %s stage %s: capture lookup failed", chain.name, stage)
            failed = True
            continue
        if path is not None:
            captures[stage] = path
    return captures, failed


def analyze_chain(
    chain: Chain,
    pcap_root: Path,
    results_dir: Path,
    run_name: str,
    overrides: ChainFilters,
) -> bool:
    """Match one chain's signed SPDUs and write its reports and plots.

    Stages whose capture is missing or unreadable are left out; reports are written
    as long as the reference and at least one downstream stage are readable.

    Returns:
        True if any stage capture could not be found or read.
    """
    captures, failed = find_chain_captures(pcap_root, chain)
    present = [stage for stage in chain.downstream if stage in captures]
    if chain.reference not in captures or not present:
        logging.info("Skipping SPDU chain %s: need %s and at least one of %s",
                     chain.name, chain.reference, ", ".join(chain.downstream))
        return failed

    filters = derive_filters(chain, captures, overrides)
    stages: dict[str, dict[str, list[SpduRecord]]] = {}
    for stage in chain.stages:
        if stage not in captures:
            continue
        keep, description = filters[stage]
        try:
            stages[stage], n_dropped = load_signed_spdus(captures[stage], keep)
        except Exception:
            if stage == chain.reference:
                raise
            logging.exception("Leaving %s out of chain %s: failed to read %s",
                              stage, chain.name, captures[stage])
            failed = True
            continue
        logging.info("%s: %d signed SPDUs, %d unique signatures (kept %s; dropped %d frames)",
                     stage, sum(map(len, stages[stage].values())), len(stages[stage]),
                     description, n_dropped)

    if len(stages) < 2:
        logging.warning("Skipping SPDU chain %s: no readable downstream capture", chain.name)
        return True

    table = match_chain(stages, chain)
    if table.empty:
        logging.warning("No signed SPDUs found in %s", captures[chain.reference])
        return failed

    output_dir = results_dir / chain.output_subdir
    output_dir.mkdir(parents=True, exist_ok=True)
    table.to_csv(output_dir / "latency_results.csv", index=False, float_format="%.6f")
    repeats_table(stages, chain.reference).to_csv(output_dir / "spdu_repeats.csv", index=False)
    summary = summarize(table, chain, run_name=run_name)
    summary.to_csv(output_dir / "results_summary.csv", index=False)

    labels = {stage: STAGE_LABELS[stage] for stage in chain.stages if stage in stages}
    plot_chain_e2e_histogram(table, output_dir, labels, chain.colors)
    plot_chain_stage_boxplot(table, output_dir, labels, chain.colors)
    plot_chain_per_message(table, output_dir, labels, chain.colors)

    log_anomalies(table)
    for _, row in summary.iterrows():
        logging.info("%s: %s/%s matched, median %s ms",
                     row["message_type"], row["samples"], row["sent"], row.get("median_ms"))
    return failed


def run_spdu_chain_analysis(
    input_dir: Path,
    results_dir: Path,
    overrides: ChainFilters | None = None,
    directions: tuple[str, ...] = DIRECTIONS,
) -> int:
    """Match signed SPDUs across the chain captures of one run, for each direction.

    Returns:
        0 on success or when the run has no chain captures, 1 if any capture could
        not be found or read (reports are still written for the readable stages).
    """
    pcap_root = get_pcap_root(input_dir)
    if pcap_root is None:
        logging.info("Skipping SPDU chain analysis because the PCAP directory is missing")
        return 0

    analysis_failed = False
    for direction in directions:
        chain = CHAINS[direction]
        try:
            analysis_failed |= analyze_chain(chain, pcap_root, results_dir,
                                             input_dir.name, overrides or ChainFilters())
        except Exception:
            logging.exception("SPDU chain %s analysis failed for run %s",
                              chain.name, input_dir.name)
            analysis_failed = True
    return 1 if analysis_failed else 0
