import logging

import contextlib
import io
import os
import sys
from binascii import unhexlify
from collections import defaultdict
from enum import Enum
from pathlib import Path

import decoder_helper
import j2735_202409
from pcap_frames import parse_frame, read_pcap

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from e2e_utils.spdu_utils import application_data  # noqa: E402


class MsgID(Enum):
    MAP = "0012"
    SPAT = "0013"
    BSM = "0014"
    SRM = "001d"
    SSM = "001e"
    TIM = "001f"
    PSM = "0020"
    SDSM = "0029"


MSG_ID_VALUES = {msg_id.value for msg_id in MsgID}


def _decodes_exactly(frame, data: bytes) -> bool:
    """Return True if `data` is one complete MessageFrame: it decodes and re-encodes to the same length.

    A match on message-ID bytes inside a header (e.g. 0x0020 in the WSMP header
    03 00 20) may still decode, but re-encodes to far fewer bytes than follow it.
    """
    try:
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            frame.from_uper(data)
            return len(frame.to_uper()) == len(data)
    except Exception:
        return False


def find_message(frame, payload_hex: str) -> tuple[str, str] | None:
    """Return (message ID hex, MessageFrame hex) of the one J2735 message in a payload, or None.

    The message is read at the start of the payload's application data (inside an
    unsecured or signed SPDU, or bare after a WSMP header). If no such framing is
    found, the payload is scanned for a known message ID at a byte boundary, keeping
    the first position that decodes as one complete MessageFrame.
    """
    try:
        payload = unhexlify(payload_hex)
    except (ValueError, TypeError):
        return None

    data, kind = application_data(payload)
    if kind in ("unsecured", "wsm"):
        if data[:2].hex() in MSG_ID_VALUES and _decodes_exactly(frame, data):
            return data[:2].hex(), data.hex()
        return None

    search_limit = (len(payload) * 2) // 3  # message starts within the first 2/3
    for offset in range(min(search_limit + 1, len(payload) - 1)):
        candidate = payload[offset:]
        if candidate[:2].hex() in MSG_ID_VALUES and _decodes_exactly(frame, candidate):
            return candidate[:2].hex(), candidate.hex()
    return None


def frames_in_direction(input_file, direction: str | None) -> set[int] | None:
    """Return the 1-based numbers of the frames captured in `direction`, or None to keep all.

    "tx" keeps frames the capturing host sent, "rx" frames it received. Frames whose
    direction is unknown (e.g. Ethernet captures, which do not record it) are always
    kept. Returns None when direction is None or the file cannot be read here
    (e.g. pcapng), in which case every frame is decoded.
    """
    if direction not in ("tx", "rx"):
        return None
    wanted = direction == "tx"
    try:
        records = list(read_pcap(Path(input_file)))
    except ValueError as error:
        print(f"Not filtering by direction: {error}")
        return None

    keep = set()
    for number, (_, frame_bytes, linktype) in enumerate(records, start=1):
        outgoing = parse_frame(frame_bytes, linktype).outgoing
        if outgoing is None or outgoing == wanted:
            keep.add(number)
    if len(keep) < len(records):
        print(f"Keeping {len(keep)} of {len(records)} frames captured in direction {direction}")
    return keep


def decode_pcap(input_file, output_dir, direction: str | None = None):
    """Decode the J2735 messages of a PCAP into a log file in `output_dir`.

    direction: "tx" to decode only frames the capturing host sent, "rx" only frames
    it received (Linux SLL captures; frames without a direction are always kept);
    None decodes every frame.
    """
    logging.disable(logging.INFO)
    
    # Initialize the message frame and ID tracking
    frame = j2735_202409.MessageFrame.MessageFrame
    msgId_count = defaultdict(int)  # dictionary to track decoded msgId and their counts
    msgId_timestamps = defaultdict(list)  # track timestamps for IPG calculation

    # Use provided directory, but keep the specific naming pattern
    decoded_dir = Path(output_dir)
    os.makedirs(decoded_dir, exist_ok=True)
    decodedFile = decoder_helper.formatFileName(input_file)
    decoded_path = decoded_dir / decodedFile
    print(f"Outputting to: {decoded_path}")

    w = open(decoded_path, "w")

    # Extract packets from the PCAP file
    packets = decoder_helper.extract_packets(
        input_file, frame_numbers=frames_in_direction(input_file, direction)
    )
    if not packets:
        raise ValueError("No UDP packets found in the selected file. Exiting.")

    # Iterate per timestamp preserving chronological order; one message per payload
    for timestamp in sorted(packets.keys()):
        for line in packets[timestamp]:
            found = find_message(frame, line.lower().strip("\n"))
            if found is None:
                continue
            msg_id, buf = found
            decoder_helper.decode(
                buf,
                frame,
                w,
                msgId_count,
                msg_id,
                timestamp,
                msgId_timestamps,
            )

    # Write the decoded message IDs and their counts to terminal
    decoder_helper.writeIds(sys.stdout, msgId_count)

    # Calculate and write IPG statistics to terminal
    decoder_helper.writeIpgStats(sys.stdout, msgId_timestamps)
    w.close()

    print("\nDecoding Complete. Check", decodedFile, "\n")
