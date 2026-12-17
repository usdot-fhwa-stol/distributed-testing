# Radio HWIL Latency Analysis

## Input Folder Setup

```text
event/
└── run_001/
    ├── pcap/
    │   ├── dut_1/
    │   │   ├── tx.pcap
    │   │   └── rx.pcap
    │   ├── proxy_1/
    │   │   ├── tx.pcap
    │   │   └── rx.pcap
    │   └── v2xhub/
    │       ├── tx.pcap
    │       └── rx.pcap
    └── csv/
        Radio/
          ├── Entities-Radio.csv
        SecureV2XMessage/
          └── TV2XMsg-SecureV2XMsg.csv
```

## Running the analysis

Run both PCAP and CSV analysis:

```bash
# event/run_001/csv/radio.csv
python run_analysis.py --input-dir event/
```

### Traffic direction

By default both directions of DUT-to-DUT traffic are analyzed (`dut_1` → `dut_2`
and `dut_2` → `dut_1`), each one only when its captures exist. This applies to the
per-hop PCAP reports, the message chain and the BSM GPS track. To analyze one
direction only:

```bash
python run_analysis.py --input-dir event/ --direction dut1-to-dut2
python run_analysis.py --input-dir event/ --direction dut2-to-dut1
```

| Direction | Per-hop PCAP reports |
|---|---|
| `dut1-to-dut2` | `dut_1`→`proxy_1`, `proxy_1`→`v2xhub_1`, `v2xhub_2`→`proxy_2`, `proxy_2`→`dut_2`, `dut_1`→`dut_2` |
| `dut2-to-dut1` | the same hops reversed |

### PCAP filename discovery

PCAP files are assigned to roles by looking for an endpoint and direction in
the filename or folder path.

Supported endpoints are:

```text
dut_1
dut_2
proxy_1
proxy_2
v2xhub_1
v2xhub_2
```

Supported directions are:

```text
tx
rx
```

Endpoint names may use forms such as:

```text
dut_1
dut-1
dut1
proxy_1
proxy-1
proxy1
```

Directions may use:

```text
tx
rx
transmit
receive
```

Examples of discoverable PCAP names include:

```text
dut_1_tx.pcap
dut-1-receive.pcap
proxy1_transmit.pcap
v2xhub_rx.pcap
```

### CSV filename discovery

#### Radio

```text
*Entities-Radio*.csv
*Radio*.csv
```

#### SecureV2XMessage

```text
*TV2XMsg-SecureV2XMsg*.csv
*SecureV2XMsg*.csv
*SecureV2X*.csv
```

If multiple files match, the first sorted match is used.


### Output

Input and output runs must have matching directory names:

```text
input-runs/
├── run_001/
├── run_002/
└── run_003/

output-runs/
├── run_001/
├── run_002/
└── run_003/
```

### J2735 decoding for per-hop reports

`pcap_decoder.py` reads one J2735 message per packet, at the start of the packet's
application data (see [Message matching](#message-matching)). Only when no SPDU or WSMP header is found does it scan
the payload for a known message ID, and then it keeps a candidate only if it decodes
and re-encodes to exactly the bytes that follow it. This avoids false positive messages.

## Latency values and run result

No latency thresholds are applied: every matched latency is reported as measured.
A run is `FAIL` in `total_data_summary.csv` only when an analysis step errors
(`ANALYSIS_ERROR`) or produces no results (`NO_RESULTS`); otherwise it is `PASS`.

## Generated Output

```text

results
|
├── run_001/
    ├── decoded/
        ├──dut_1_tx
            ├── decoded_tx.log
    └── pcap/
      ├── dut_1_to_proxy_1/
      │   ├── latency_results.csv
      │   ├── results_summary.csv
      │   └── plot files
      ├── proxy_1_to_dut_1/
      │   ├── latency_results.csv
      │   ├── results_summary.csv
      │   └── plot files
      ├── full_chain_dut_1_to_dut_2/   (and full_chain_dut_2_to_dut_1/)
      │   ├── latency_results.csv
      │   ├── results_summary.csv
      │   ├── spdu_repeats.csv
      │   └── plot files
      └── dut_2_bsm_gps/   (and dut_1_bsm_gps/)
          ├── bsm_positions.csv
          └── bsm_gps_track.png
    └── csv/
      ├── Radio/
      │   ├── latency_results.csv
      │   ├── results_summary.csv
      │   └── plot files
      ├── SecureV2XMessage/
      │   ├── latency_results.csv
      │   ├── results_summary.csv
      │   └── plot files
      └── total_data_summary.csv
```

## Summary Columns

Each individual `results_summary.csv` holds latency statistics (`samples`,
`min_ms`, `max_ms`, `mean_ms`, `median_ms`, `p95_ms`, `p99_ms`, `jitter_ms`,
`std_dev_ms`).

The consolidated `total_data_summary.csv`:

```text
run_name
run_result
failure_reason
```

## Message Chain Latency

`analysis_message_chain.py` runs as part of `run_analysis.py` and writes to
`pcap/full_chain_<direction>/`. It follows each message sent by the sending DUT
through the captures below (see [Message matching](#message-matching)). Stages whose PCAP is missing or unreadable are left out; the
reports and plots are produced as long as the sending DUT's tx capture and at least
one later stage (e.g. only the two DUT captures) are readable. Each stage keeps the
same plot colour whether or not the other stages are present. An unreadable
capture is still logged as an error and marks the run as `ANALYSIS_ERROR`.

| Stage | `dut_1_to_dut_2` PCAP | `dut_2_to_dut_1` PCAP | Default frame filter |
|---|---|---|---|
| reference | `dut_1/tx` | `dut_2/tx` | outgoing frames (Linux SLL); all frames otherwise |
| 1 | `proxy_1/rx` | `proxy_2/rx` | drop frames whose source appears in the stage 2 capture, in case of echo |
| 2 | `proxy_2/tx` | `proxy_1/tx` | none |
| 3 | `dut_2/rx` | `dut_1/rx` | none |

Override a default filter with IP or MAC addresses (applies to every run):

```bash
python run_analysis.py --input-dir event/ \
  --dut1-dst ff02::1 \
  --proxy1-src 00:00:00:1e:5c:f6 \
  --dut2-src 80f8:f80:f80f:80f8::3e:7eff
```

The `dut_2_to_dut_1` chain uses `--dut2-dst`, `--proxy2-src` and `--dut1-src`
in the same way.

Each stage is matched to its earliest copy of the message with no ordering
assumed, so clock offsets appear as anomalies instead of missed matches.

### Message matching

By default (`--match-mode auto`) each message is matched by its signature, and by
its payload when it has no usable signature:

| Message | Matching key (`match_key`) | `match_by` |
|---|---|---|
| Signed IEEE 1609.2 SPDU with an ECDSA NIST P-256 signature (x-only or compressed rSig) | `sig:` + rSig ‖ sSig | `signature` |
| Any other message | `payload:` + SHA-256 of its application data (see below) | `payload` |

The application data is what the message carries, independent of how it is wrapped,
because proxies may forward a message differently from how the DUT sent it (e.g. a
DUT sends a J2735 frame inside an unsecured 1609.2 SPDU and the proxy forwards the
bare J2735 frame):

| Payload | Application data |
|---|---|
| Unsecured SPDU, or signed SPDU with embedded data | the embedded data (e.g. the J2735 MessageFrame) |
| WSMP frame without a 1609.2 SPDU (N-header extensions supported) | the WSM data |
| Other SPDU (e.g. encrypted) | the SPDU bytes |
| None of the above | the whole WSMP/UDP payload |

Other modes:

```bash
python run_analysis.py --input-dir event/ --match-mode signature  # signed SPDUs only (previous behaviour)
python run_analysis.py --input-dir event/ --match-mode payload    # payload for every message, e.g. to cross-check
```

Payload matching assumes every message's bytes are unique. If the sending DUT sends
byte-identical messages more than once, they are combined into one row matched at the
first copy, a warning is logged, and every copy is listed in `spdu_repeats.csv`.

### Output

| File | Content |
|---|---|
| `latency_results.csv` | One row per sent message: `match_key`, `match_by`, `psid`, `spdu_hex`, `t_<stage>` (epoch s), `lat_<stage>_ms` (from the reference send), `n_<stage>` (copies captured), `anomalies` |
| `results_summary.csv` | One row per stage (`message_type` such as `dut_1->proxy_1`): statistics and `sent`, `sent_by_signature`, `sent_by_payload`, `missing`, `negative`, `out_of_order`, `spdu_mismatch` counts |
| `spdu_repeats.csv` | Messages captured more than once at any stage, with every timestamp |
| `spdu_e2e_latency.png` | Histogram and boxplot of reference → last-stage latency |
| `spdu_latency_by_stage.png` | Boxplot per stage |
| `spdu_latency_per_message.png` | One row per message, one dot per stage, sorted by end-to-end latency |
| `spdu_latency_per_message_timeline.png` | Same dots, with each message at its UTC send time on the y axis (first message on top) |

Anomaly tags (`;`-separated):

| Tag | Meaning |
|---|---|
| `missing:<stage>` | message never captured at the stage |
| `negative:<stage>` | captured before the reference send |
| `order:<a>><b>` | captured at stage b before stage a |
| `spdu_mismatch:<stage>` | same signature, different SPDU bytes (never raised for payload matches) |

### Dependencies

Install dependencies from the `requirements.txt` file (assuming python version 3.12):

```bash
python -m pip install -r requirements.txt
```

Next, refer to [install_dependencies.sh](../../encoding_decoding_tools/msg_gen/install_dependencies.sh) to install the `j2735_202409` package.

## DUT 2 BSM GPS Track

`analysis_bsm_gps.py` runs as part of `run_analysis.py` and writes to
`pcap/dut_2_bsm_gps/`. It plots the positions of the BSMs that `dut_1` sent, as
received by `dut_2`. For the reverse direction (`dut_2/tx` and `dut_1/rx`
present) it writes the BSMs `dut_2` sent, as received by `dut_1`, to
`pcap/dut_1_bsm_gps/`. Received BSMs are matched to the sending DUT with the same keys as the message
chain (signature, falling back to payload; `--match-mode` applies); BSMs from
other senders are ignored, and each message is kept once even if it was received
several times.

| File | Content |
|---|---|
| `bsm_positions.csv` | One row per BSM: receive `timestamp`, `src`, `match_key`, `copies`, `bsm_id`, `msg_cnt`, `sec_mark`, `lat_deg`, `lon_deg`, `elev_m`, `speed_mps`, `heading_deg`, and `east_m` / `north_m` from the first fix |
| `bsm_gps_track.png` | Positions in metres from the first fix, coloured by receive time |

It can also be run on its own:

```bash
python analysis_bsm_gps.py --sender-pcap event/run_001/pcap/dut_1/tx.pcap \
  --receiver-pcap event/run_001/pcap/dut_2/rx.pcap --output-dir gps_out/
```

Requires `j2735_202409` in addition to the message chain dependencies. The J2735
payload is read from signed SPDUs that embed it with a SHA-256 hash, and from
unsecured SPDUs.
