"""Extract and plot the GPS positions of one DUT's BSMs as received by the other DUT."""

import argparse
import logging
import math
import sys
from pathlib import Path

import pandas as pd
from j2735_202409 import MessageFrame

from analysis_pcap import DIRECTIONS, DUT1_TO_DUT2, DUT2_TO_DUT1, get_pcap_root, get_pcaps
from analysis_message_chain import MATCH_AUTO, MATCH_MODES, load_spdus, message_key
from pcap_frames import parse_frame, read_pcap
from plots_and_summaries import plot_bsm_track

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from e2e_utils.spdu_utils import application_data  # noqa: E402

# direction -> (sender capture, receiver capture, output subdirectory, plot title)
BSM_ROUTES = {
    DUT1_TO_DUT2: ("dut_1_tx", "dut_2_rx", Path("pcap") / "dut_2_bsm_gps",
                   "GPS trajectory in BSM received by DUT2"),
    DUT2_TO_DUT1: ("dut_2_tx", "dut_1_rx", Path("pcap") / "dut_1_bsm_gps",
                   "GPS trajectory in BSM received by DUT1"),
}
PLOT_TITLE = BSM_ROUTES[DUT1_TO_DUT2][3]
BSM_MESSAGE_ID = 20

# J2735 units and "unavailable" sentinels
LAT_LON_SCALE = 1e-7          # 1/10 microdegree
LAT_UNAVAILABLE = 900000001
LON_UNAVAILABLE = 1800000001
ELEV_SCALE = 0.1              # m
ELEV_UNAVAILABLE = -4096
SPEED_SCALE = 0.02            # m/s
SPEED_UNAVAILABLE = 8191
HEADING_SCALE = 0.0125        # degrees
HEADING_UNAVAILABLE = 28800

EARTH_RADIUS_M = 6371008.8


def extract_j2735(payload: bytes, mode: str = MATCH_AUTO) -> tuple[bytes, str | None] | None:
    """Return (J2735 UPER bytes, matching key or None) carried by a payload.

    The J2735 frame is the application data of the payload
    (spdu_utils.application_data): embedded in an unsecured or signed SPDU, or carried
    bare in a WSMP frame. Returns None for anything else. The key comes from
    analysis_message_chain.message_key (signature, or payload hash as fallback); it is
    None when `mode` cannot key the message (e.g. an unsigned BSM in "signature" mode).
    """
    j2735, kind = application_data(payload)
    if kind not in ("unsecured", "wsm"):
        return None
    key, _ = message_key(payload, mode)
    return j2735, key.key if key is not None else None


def _scaled(value: int, scale: float, unavailable: int) -> float | None:
    return None if value == unavailable else value * scale


def decode_bsm(uper: bytes) -> dict | None:
    """Decode a J2735 MessageFrame and return the BSM core fields, or None if it is not a BSM."""
    try:
        MessageFrame.MessageFrame.from_uper(uper)
    except Exception:
        return None
    frame = MessageFrame.MessageFrame.get_val()
    if frame["messageId"] != BSM_MESSAGE_ID:
        return None
    core = frame["value"][1]["coreData"]
    return {
        "bsm_id": core["id"].hex(),
        "msg_cnt": core["msgCnt"],
        "sec_mark": core["secMark"],
        "lat_deg": _scaled(core["lat"], LAT_LON_SCALE, LAT_UNAVAILABLE),
        "lon_deg": _scaled(core["long"], LAT_LON_SCALE, LON_UNAVAILABLE),
        "elev_m": _scaled(core["elev"], ELEV_SCALE, ELEV_UNAVAILABLE),
        "speed_mps": _scaled(core["speed"], SPEED_SCALE, SPEED_UNAVAILABLE),
        "heading_deg": _scaled(core["heading"], HEADING_SCALE, HEADING_UNAVAILABLE),
    }


def sent_keys(path: Path, mode: str = MATCH_AUTO) -> set[str]:
    """Return the matching keys of the messages sent by the capturing host."""
    sent, _ = load_spdus(path, lambda frame: frame.outgoing is not False, mode)
    return set(sent)


def load_received_bsms(
    path: Path,
    keys: set[str] | None = None,
    mode: str = MATCH_AUTO,
) -> pd.DataFrame:
    """Decode the BSMs received in a capture, keeping one row per message.

    Frames the capturing host sent are skipped. Messages captured more than once
    (same matching key) are reduced to their first copy, with the count kept in
    ``copies``.

    Args:
        path: Capture taken on the receiving device.
        keys: If given, keep only BSMs with one of these matching keys.
        mode: Match mode passed to analysis_message_chain.message_key.

    Returns:
        One row per BSM with timestamp, src, match_key, copies and the BSM core fields.
    """
    rows: list[dict] = []
    first_row: dict[str, dict] = {}

    for timestamp, frame, linktype in read_pcap(path):
        info = parse_frame(frame, linktype)
        if not info.payload or info.outgoing:
            continue
        extracted = extract_j2735(info.payload, mode)
        if extracted is None:
            continue
        uper, key = extracted
        if keys is not None and key not in keys:
            continue

        if key is not None and key in first_row:
            first_row[key]["copies"] += 1
            continue
        bsm = decode_bsm(uper)
        if bsm is None:
            continue

        row = {"timestamp": timestamp, "src": ",".join(sorted(map(str, info.src))),
               "match_key": key, "copies": 1, **bsm}
        rows.append(row)
        if key is not None:
            first_row[key] = row

    return pd.DataFrame(rows)


def add_local_offsets(bsms: pd.DataFrame) -> None:
    """Add east_m / north_m columns, measured from each sender's first valid fix."""
    bsms["east_m"] = float("nan")
    bsms["north_m"] = float("nan")
    for _, group in bsms.dropna(subset=["lat_deg", "lon_deg"]).groupby("src"):
        ref_lat, ref_lon = group.iloc[0][["lat_deg", "lon_deg"]]
        metres_per_degree = EARTH_RADIUS_M * math.radians(1)
        bsms.loc[group.index, "east_m"] = (
            metres_per_degree * (group["lon_deg"] - ref_lon) * math.cos(math.radians(ref_lat))
        )
        bsms.loc[group.index, "north_m"] = metres_per_degree * (group["lat_deg"] - ref_lat)


def analyze_capture(
    pcap_path: Path,
    output_dir: Path,
    title: str,
    keys: set[str] | None = None,
    mode: str = MATCH_AUTO,
) -> pd.DataFrame:
    """Write bsm_positions.csv and bsm_gps_track.png for the BSMs received in one capture.

    Args:
        pcap_path: Capture taken on the receiving device.
        output_dir: Directory for the outputs.
        title: Plot title.
        keys: If given, keep only BSMs with one of these matching keys.
        mode: Match mode (signature first with payload fallback by default).
    """
    bsms = load_received_bsms(pcap_path, keys, mode)
    if bsms.empty or bsms[["lat_deg", "lon_deg"]].dropna().empty:
        logging.warning("No BSMs with a position received in %s", pcap_path)
        return bsms

    bsms = bsms.sort_values("timestamp", ignore_index=True)
    add_local_offsets(bsms)
    output_dir.mkdir(parents=True, exist_ok=True)
    bsms.to_csv(output_dir / "bsm_positions.csv", index=False, float_format="%.7f")
    plot_bsm_track(bsms, output_dir, title=title)

    for src, group in bsms.groupby("src"):
        logging.info(
            "%s from %s: %d BSMs (%d copies), track spans %.0f m E-W x %.0f m N-S",
            title, src, len(group), int(group["copies"].sum()),
            group["east_m"].max() - group["east_m"].min(),
            group["north_m"].max() - group["north_m"].min(),
        )
    return bsms


def run_bsm_gps_analysis(
    input_dir: Path,
    results_dir: Path,
    directions: tuple[str, ...] = DIRECTIONS,
    match_mode: str = MATCH_AUTO,
) -> int:
    """Plot the positions of the BSMs one DUT sent and the other received, for each direction.

    Returns:
        0 on success or when the run lacks the needed captures, 1 on error.
    """
    pcap_root = get_pcap_root(input_dir)
    if pcap_root is None:
        return 0
    try:
        captures = get_pcaps(pcap_root)
    except Exception:
        logging.exception("BSM GPS analysis failed for run %s", input_dir.name)
        return 1

    analysis_failed = False
    for direction in directions:
        sender, receiver, output_subdir, title = BSM_ROUTES[direction]
        if sender not in captures or receiver not in captures:
            logging.info("Skipping BSM GPS analysis: need %s and %s captures", sender, receiver)
            continue
        try:
            analyze_capture(captures[receiver], results_dir / output_subdir, title=title,
                            keys=sent_keys(captures[sender], match_mode), mode=match_mode)
        except Exception:
            logging.exception("BSM GPS analysis %s -> %s failed for run %s",
                              sender, receiver, input_dir.name)
            analysis_failed = True
    return 1 if analysis_failed else 0


def main() -> int:
    """Plot the positions of the BSMs a sender capture sent, as received in another capture."""
    parser = argparse.ArgumentParser(
        description="Plot GPS positions of BSMs sent in one PCAP and received in another.")
    parser.add_argument("--sender-pcap", type=Path, required=True,
                        help="Capture taken on the sending device (e.g. DUT 1).")
    parser.add_argument("--receiver-pcap", type=Path, required=True,
                        help="Capture taken on the receiving device (e.g. DUT 2).")
    parser.add_argument("--output-dir", type=Path, required=True, help="Directory for the CSV and plot.")
    parser.add_argument("--title", default=PLOT_TITLE, help="Plot title.")
    parser.add_argument("--match-mode", choices=MATCH_MODES, default=MATCH_AUTO,
                        help="Match by signature, falling back to payload (auto, default), "
                             "by signature only, or by payload only.")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    bsms = analyze_capture(args.receiver_pcap, args.output_dir, title=args.title,
                           keys=sent_keys(args.sender_pcap, args.match_mode),
                           mode=args.match_mode)
    return 0 if not bsms.empty else 1


if __name__ == "__main__":
    sys.exit(main())
