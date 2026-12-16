"""Measure per-message latency along a chain of PCAP captures.

Messages are matched across captures by their IEEE 1609.2 signature when they carry a
supported one, and otherwise by a hash of their payload bytes (see message_key).
"""

import hashlib
import logging
import sys
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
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
from e2e_utils.spdu_utils import application_data, locate_spdu, signature_key, spdu_bytes  # noqa: E402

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

# How messages are matched across captures
MATCH_AUTO = "auto"            # signature when available, payload otherwise
MATCH_SIGNATURE = "signature"  # signed SPDUs with a supported signature only
MATCH_PAYLOAD = "payload"      # payload bytes for every message
MATCH_MODES = (MATCH_AUTO, MATCH_SIGNATURE, MATCH_PAYLOAD)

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
    """One captured copy of a message.

    spdu is the hex of the matched content (the signed 1609.2 SPDU, or the application
    data for payload matches); psid comes from the WSMP header (None if absent); match_by is
    "signature" or "payload"; stage identifies the capture stage; src records the source
    address or addresses observed in this frame.
    """

    timestamp: float
    spdu: str
    psid: int | None
    stage: str
    src: frozenset[Address]
    match_by: str = MATCH_SIGNATURE
    occurrence_type: str = "unclassified"


@dataclass(frozen=True)
class MessageKey:
    """How one captured message is identified across captures."""

    key: str
    match_by: str
    content: bytes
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

    # Keep all near-proxy RX frames. Echo classification will be done
    # later using message identity, rather than filtering by source address.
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


def message_key(payload: bytes, mode: str = MATCH_AUTO) -> tuple[MessageKey | None, str]:
    """Return the matching key of one message, or (None, reason) if it cannot be matched.

    A signed SPDU with an ECDSA NIST P-256 signature (x-only or compressed) is keyed
    "sig:<r||s hex>" unless mode is "payload". Any other message is keyed
    "payload:<sha256>" of its application data (spdu_utils.application_data): the
    J2735 frame inside an unsecured SPDU, the WSM data of a WSMP frame without an
    SPDU, and so on. Proxies may strip or add the 1609.2 wrapper when forwarding, so
    the key is the same in every capture. Mode "signature" skips these messages.

    Returns:
        (key, "") or (None, reason) with reason "unsupported_signature" or "unsigned".
    """
    spdu_info = locate_spdu(payload)
    anchored = spdu_info.recognised and spdu_info.anchored
    content = spdu_bytes(payload, spdu_info) if anchored else payload
    psid = spdu_info.psid if anchored else None

    if mode != MATCH_PAYLOAD and anchored and spdu_info.is_signed:
        signature = signature_key(content)
        if signature is not None:
            return MessageKey(f"sig:{signature}", MATCH_SIGNATURE, content, psid), ""
        if mode == MATCH_SIGNATURE:
            return None, "unsupported_signature"
    elif mode == MATCH_SIGNATURE:
        return None, "unsigned"

    data, _ = application_data(payload)
    digest = hashlib.sha256(data).hexdigest()
    return MessageKey(f"payload:{digest}", MATCH_PAYLOAD, data, psid), ""


def load_spdus(
    path: Path,
    keep: Keep,
    stage: str,
    mode: str = MATCH_AUTO,
) -> tuple[dict[str, list[SpduRecord]], int]:
    """Read the messages of the frames that pass `keep`, grouped by matching key.

    Returns:
        (key -> copies sorted by timestamp, number of frames dropped by `keep`).
    """
    by_key: defaultdict[str, list[SpduRecord]] = defaultdict(list)
    n_dropped = 0
    skipped: Counter = Counter()

    for timestamp, frame, linktype in read_pcap(path):
        info = parse_frame(frame, linktype)
        if not info.payload:
            continue
        if not keep(info):
            n_dropped += 1
            continue

        key, reason = message_key(info.payload, mode)
        if key is None:
            skipped[reason] += 1
            continue
        
        by_key[key.key].append(
            SpduRecord(
                timestamp=timestamp, 
                spdu=key.content.hex(), 
                psid=key.psid, 
                stage=stage, 
                src=frozenset(info.src),
                match_by=key.match_by
            )
        )

    if skipped["unsupported_signature"]:
        logging.warning("%s: skipped %d signed SPDUs with an unsupported signature format",
                        path.name, skipped["unsupported_signature"])
    if skipped["unsigned"]:
        logging.info("%s: skipped %d messages without a signature (match mode %s)",
                     path.name, skipped["unsigned"], mode)
    for copies in by_key.values():
        copies.sort(key=lambda record: record.timestamp)
    return dict(by_key), n_dropped


def match_by_counts(records: dict[str, list[SpduRecord]]) -> Counter:
    """Count unique keys per match method ("signature" / "payload")."""
    return Counter(copies[0].match_by for copies in records.values())

def classify_proxy_echoes(
    stages: dict[str, dict[str, list[SpduRecord]]],
    chain: Chain,
) -> int:
    """Classify near-proxy RX occurrences that match far-proxy TX messages.
    
    An occurrence is classified as an echo when:
    - Its message key also appears in the far-proxy TX capture
    - Its source address overlaps a source address recorded in that TX capture.

    All other near-proxy RX occurrences are classified as legitimate.

    Returns the number of occurrences classified as echoes.
    """
    near_rx = chain.stages[1]
    far_tx = chain.stages[2]

    if near_rx not in stages or far_tx not in stages:
        return 0

    far_sources_by_key = {
        key: frozenset(
            address
            for record in copies
            for address in record.src
        )
        for key, copies in stages[far_tx].items()
    }

    echo_count = 0

    for key, copies in stages[near_rx].items():
        far_sources = far_sources_by_key.get(key, frozenset())

        classified = []
        for record in copies:
            is_echo = bool(record.src & far_sources)

            if is_echo:
                echo_count += 1

            classified.append(
                replace(
                    record,
                    occurrence_type="echo" if is_echo else "legitimate",
                )
            )

        stages[near_rx][key] = classified
    
    return echo_count


def find_anomalies(row: dict, reference: str, downstream: tuple[str, ...]) -> list[str]:
    """Return anomaly tags for one matched message.

    Tags: ``missing:<stage>`` (never captured), ``negative:<stage>`` (captured before
    the reference send), ``order:<a>><b>`` (captured before an earlier stage) and
    ``spdu_mismatch:<stage>`` (same signature, different SPDU bytes; never raised for
    payload matches, whose bytes are equal by definition).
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
    """Match every reference message to its earliest copy at each downstream stage.

    No ordering in time is assumed; time inconsistencies are reported by find_anomalies.

    Returns:
        One row per reference matching key, sorted by reference send time, with columns
        match_key, match_by, psid, spdu_hex, t_<stage>, lat_<stage>_ms, n_<stage> and
        anomalies.
    """
    reference = chain.reference
    downstream = tuple(stage for stage in chain.downstream if stage in stages)
    rows = []
    for key, copies in stages[reference].items():
        sent = copies[0]
        row = {"match_key": key, "match_by": sent.match_by, "psid": sent.psid,
               "spdu_hex": sent.spdu, f"t_{reference}": sent.timestamp}
        for stage in downstream:
            first = stages[stage].get(key, [None])[0]
            row[f"t_{stage}"] = first.timestamp if first else None
            row[f"lat_{stage}_ms"] = (first.timestamp - sent.timestamp) * 1000 if first else None
            row[f"spdu_{stage}"] = first.spdu if first else None
        for stage in (reference, *downstream):
            row[f"n_{stage}"] = len(stages[stage].get(key, []))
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
            "sent_by_signature": int((table["match_by"] == MATCH_SIGNATURE).sum()),
            "sent_by_payload": int((table["match_by"] == MATCH_PAYLOAD).sum()),
            "missing": counts[f"missing:{stage}"],
            "negative": counts[f"negative:{stage}"],
            "out_of_order": sum(n for tag, n in counts.items()
                                if tag.startswith("order:") and tag.endswith(f">{stage}")),
            "spdu_mismatch": counts[f"spdu_mismatch:{stage}"],
        })
        summaries.append(summary)
    return pd.DataFrame(summaries)


def repeats_table(stages: dict[str, dict[str, list[SpduRecord]]], reference: str) -> pd.DataFrame:
    """List reference messages captured more than once at any stage, with every timestamp."""
    rows = []
    for key, sent in stages[reference].items():
        copies = {stage: stages[stage].get(key, []) for stage in stages}
        if all(len(c) <= 1 for c in copies.values()):
            continue
        row = {"match_key": key, "match_by": sent[0].match_by, f"t_{reference}": sent[0].timestamp}
        row.update({f"n_{stage}": len(c) for stage, c in copies.items()})
        row.update({f"timestamps_{stage}": ";".join(f"{r.timestamp:.6f}" for r in c)
                    for stage, c in copies.items()})
        rows.append(row)
    if not rows:
        return pd.DataFrame(columns=["match_key"])
    return pd.DataFrame(rows).sort_values(f"t_{reference}", ignore_index=True)


def log_anomalies(table: pd.DataFrame) -> None:
    """Log each anomaly tag's count with a few example matching keys."""
    counts = anomaly_counts(table)
    if not counts:
        logging.info("No matching anomalies")
        return
    for tag, count in sorted(counts.items()):
        examples = table.loc[table["anomalies"].str.split(";").apply(lambda tags: tag in tags),
                             "match_key"].head(ANOMALY_EXAMPLES)
        logging.warning("Anomaly %s: %d (e.g. %s)", tag, count,
                        ", ".join(key[:24] for key in examples))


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
    match_mode: str = MATCH_AUTO,
) -> bool:
    """Match one chain's messages and write its reports and plots.

    Stages whose capture is missing or unreadable are left out; reports are written
    as long as the reference and at least one downstream stage are readable.

    Returns:
        True if any stage capture could not be found or read.
    """
    captures, failed = find_chain_captures(pcap_root, chain)
    present = [stage for stage in chain.downstream if stage in captures]
    if chain.reference not in captures or not present:
        logging.info("Skipping message chain %s: need %s and at least one of %s",
                     chain.name, chain.reference, ", ".join(chain.downstream))
        return failed

    filters = derive_filters(chain, captures, overrides)
    stages: dict[str, dict[str, list[SpduRecord]]] = {}
    for stage in chain.stages:
        if stage not in captures:
            continue
        keep, description = filters[stage]
        try:
            stages[stage], n_dropped = load_spdus(captures[stage], keep, stage, match_mode)
        except Exception:
            if stage == chain.reference:
                raise
            logging.exception("Leaving %s out of chain %s: failed to read %s",
                              stage, chain.name, captures[stage])
            failed = True
            continue
        by = match_by_counts(stages[stage])
        logging.info("%s: %d messages, %d unique (%d by signature, %d by payload; "
                     "kept %s; dropped %d frames)",
                     stage, sum(map(len, stages[stage].values())), len(stages[stage]),
                     by[MATCH_SIGNATURE], by[MATCH_PAYLOAD], description, n_dropped)

    if len(stages) < 2:
        logging.warning("Skipping message chain %s: no readable downstream capture", chain.name)
        return True

    table = match_chain(stages, chain)
    if table.empty:
        logging.warning("No matchable messages (match mode %s) found in %s",
                        match_mode, captures[chain.reference])
        return failed

    resent = int((table[f"n_{chain.reference}"] > 1).sum())
    if resent:
        logging.warning("%s: %d message(s) were sent more than once with identical %s; each "
                        "is matched at its first copy (see spdu_repeats.csv)",
                        chain.reference, resent,
                        "content" if (table["match_by"] == MATCH_PAYLOAD).any() else "signature")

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


def run_message_chain_analysis(
    input_dir: Path,
    results_dir: Path,
    overrides: ChainFilters | None = None,
    directions: tuple[str, ...] = DIRECTIONS,
    match_mode: str = MATCH_AUTO,
) -> int:
    """Match messages across the chain captures of one run, for each direction.

    Returns:
        0 on success or when the run has no chain captures, 1 if any capture could
        not be found or read (reports are still written for the readable stages).
    """
    pcap_root = get_pcap_root(input_dir)
    if pcap_root is None:
        logging.info("Skipping message chain analysis because the PCAP directory is missing")
        return 0

    analysis_failed = False
    for direction in directions:
        chain = CHAINS[direction]
        try:
            analysis_failed |= analyze_chain(chain, pcap_root, results_dir, input_dir.name,
                                             overrides or ChainFilters(), match_mode)
        except Exception:
            logging.exception("Message chain %s analysis failed for run %s",
                              chain.name, input_dir.name)
            analysis_failed = True
    return 1 if analysis_failed else 0
