"""
Run CSV and PCAP latency analysis for every run under a parent folder.
"""

import argparse
import logging
import sys
from pathlib import Path

import analysis_bsm_gps
import analysis_csv
import analysis_pcap
import analysis_message_chain
import pandas as pd
from analysis_pcap import DIRECTIONS
from pcap_frames import parse_address


def parse_arguments() -> argparse.Namespace:
    """Read the command-line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Run PCAP and CSV latency analysis for every run under an "
            "input directory."
        )
    )
    parser.add_argument(
        "--input-dir",
        type=Path,
        required=True,
        help=(
            "Parent directory containing the run directories. Results are "
            "written to a results directory beside this parent directory."
        ),
    )
    parser.add_argument(
        "--direction",
        choices=("both", *DIRECTIONS),
        default="both",
        help=(
            "Direction of DUT-to-DUT traffic to analyze (default: both, when "
            "the captures exist)."
        ),
    )
    parser.add_argument(
        "--match-mode",
        choices=analysis_message_chain.MATCH_MODES,
        default=analysis_message_chain.MATCH_AUTO,
        help=(
            "How messages are matched across captures in the message chain and "
            "BSM GPS analyses: by 1609.2 signature, falling back to the payload "
            "bytes for unsigned messages (auto, default), by signature only, or "
            "by payload only."
        ),
    )
    parser.add_argument(
        "--dut1-dst",
        nargs="+",
        type=parse_address,
        metavar="ADDR",
        help=(
            "Message chain: keep only dut_1 tx frames sent to these IP/MAC "
            "addresses (default: outgoing frames)."
        ),
    )
    parser.add_argument(
        "--proxy1-src",
        nargs="+",
        type=parse_address,
        metavar="ADDR",
        help=(
            "Message chain: keep only proxy_1 rx frames from these IP/MAC "
            "addresses (default: drop frames sent by the proxy_2 tx source)."
        ),
    )
    parser.add_argument(
        "--dut2-src",
        nargs="+",
        type=parse_address,
        metavar="ADDR",
        help=(
            "Message chain: keep only dut_2 rx frames from these IP/MAC "
            "addresses (default: all frames)."
        ),
    )
    parser.add_argument(
        "--dut2-dst",
        nargs="+",
        type=parse_address,
        metavar="ADDR",
        help=(
            "Reverse message chain: keep only dut_2 tx frames sent to these "
            "IP/MAC addresses (default: outgoing frames)."
        ),
    )
    parser.add_argument(
        "--proxy2-src",
        nargs="+",
        type=parse_address,
        metavar="ADDR",
        help=(
            "Reverse message chain: keep only proxy_2 rx frames from these IP/MAC "
            "addresses (default: drop frames sent by the proxy_1 tx source)."
        ),
    )
    parser.add_argument(
        "--dut1-src",
        nargs="+",
        type=parse_address,
        metavar="ADDR",
        help=(
            "Reverse message chain: keep only dut_1 rx frames from these IP/MAC "
            "addresses (default: all frames)."
        ),
    )
    return parser.parse_args()


def discover_runs(input_dir: Path) -> tuple[list[Path], Path]:
    """Find all run directories directly inside the input directory."""
    input_dir = input_dir.expanduser().resolve()

    if not input_dir.is_dir():
        raise FileNotFoundError(
            f"Input directory does not exist: {input_dir}"
        )

    # Ignore folders that dont contain run data
    ignored_names = {
        "decoded",
        "__pycache__",
    }

    # Sort file paths to process runs in order
    run_directories = sorted(
        (
            path.resolve()
            for path in input_dir.iterdir()
            if path.is_dir()
            and path.name not in ignored_names
            and not path.name.startswith(".")
        ),
        key=lambda path: path.name.casefold(),
    )

    if not run_directories:
        raise FileNotFoundError(
            f"No run directories found inside {input_dir}"
        )

    # Create the results folder under the same parent as the input directory.
    results_root = (input_dir.parent / "results").resolve()
    return run_directories, results_root


def read_run_summary_files(results_dir: Path) -> pd.DataFrame:
    """Read all generated result summaries for a run."""
    if not results_dir.is_dir():
        return pd.DataFrame()

    # Search for summary files based on file name, and process in sorted order
    summary_file_paths = sorted(
        (
            path
            for path in results_dir.rglob("results_summary.csv")
            if path.is_file()
        ),
        key=lambda path: str(path).casefold(),
    )

    summary_dfs: list[pd.DataFrame] = []

    # Read in data from summary csv
    for summary_file_path in summary_file_paths:
        try:
            summary_df = pd.read_csv(summary_file_path)
        except (
            OSError,
            pd.errors.EmptyDataError,
            pd.errors.ParserError,
            UnicodeDecodeError,
        ) as error:
            logging.error(
                "Failed to read summary %s: %s",
                summary_file_path,
                error,
            )
            continue

        if summary_df.empty:
            logging.warning("Summary file is empty: %s", summary_file_path)
            continue

        # Get the relative path of the summary file from the results directory
        # /results/run_001/summary.csv -> /run_001/summary.csv
        relative_file = summary_file_path.relative_to(results_dir)

        # run directory
        relative_parent = summary_file_path.parent.relative_to(results_dir)

        # Overwrite/assign metadata columns to avoid "already exists" errors
        summary_df["summary_file"] = str(relative_file)
        summary_df["test_name"] = str(relative_parent)
        summary_df["run_name"] = results_dir.name

        # Reorder DataFrame so context columns appear as the first columns
        metadata_cols = ["run_name", "test_name", "summary_file"]
        other_cols = [c for c in summary_df.columns if c not in metadata_cols]
        summary_df = summary_df[metadata_cols + other_cols]

        summary_dfs.append(summary_df)

    if not summary_dfs:
        return pd.DataFrame()

    return pd.concat(summary_dfs, ignore_index=True)


def get_run_result(
    summary: pd.DataFrame,
    analysis_failed: bool,
) -> tuple[str, str]:
    """Return the overall result and failure reason for one run."""
    if analysis_failed:
        return "FAIL", "ANALYSIS_ERROR"

    if summary.empty:
        return "FAIL", "NO_RESULTS"

    return "PASS", ""


def save_run_summary(
    run_dir: Path,
    results_dir: Path,
    run_result: str,
    failure_reason: str,
) -> Path:
    """Write the combined detailed summary for one run."""
    summary = read_run_summary_files(results_dir)

    # Write a blank summary if any failure prevent finishing analysis
    if summary.empty:
        summary = pd.DataFrame(
            [
                {
                    "run_name": run_dir.name,
                    "test_name": "",
                    "summary_file": "",
                    "run_result": run_result,
                    "failure_reason": failure_reason,
                }
            ]
        )
    else:
        summary["run_result"] = run_result
        summary["failure_reason"] = failure_reason

    # Save summary to results/run folder
    results_dir.mkdir(parents=True, exist_ok=True)
    output_file = results_dir / f"{run_dir.name}_summary.csv"
    summary.to_csv(output_file, index=False)

    logging.info("Run summary written to %s", output_file)
    return output_file.resolve()


def write_total_summary(
    results_root: Path,
    run_results: list[dict[str, str]],
) -> Path:
    """Write one simple PASS or FAIL result for each run."""
    total_summary = pd.DataFrame(
        run_results,
        columns=["run_name", "run_result", "failure_reason"],
    )

    # Keep the final summary at the top of the results folder
    results_root.mkdir(parents=True, exist_ok=True)
    output_file = results_root / "total_data_summary.csv"
    total_summary.to_csv(output_file, index=False)

    logging.info("Total summary written to %s", output_file)
    return output_file.resolve()


def analyze_run(
    input_dir: Path,
    results_dir: Path,
    chain_filters: analysis_message_chain.ChainFilters,
    directions: tuple[str, ...],
    match_mode: str,
) -> bool:
    """Run the PCAP and CSV analysis for one run."""
    logging.info("============================================================")
    logging.info("Processing run: %s", input_dir.name)
    logging.info("Input: %s", input_dir)
    logging.info("Output: %s", results_dir)

    # Create reults directory
    results_dir.mkdir(parents=True, exist_ok=True)
    analysis_failed = False

    # Run pcap then csv analysis_csv and mark status as failed if either produces an error
    try:
        status = analysis_pcap.run_pcap_analysis(
            input_dir=input_dir,
            results_dir=results_dir,
            directions=directions,
        )
        analysis_failed = analysis_failed or status != 0
    except Exception:
        logging.exception(
            "PCAP analysis error for %s",
            input_dir.name,
        )
        analysis_failed = True

    try:
        status = analysis_message_chain.run_message_chain_analysis(
            input_dir=input_dir,
            results_dir=results_dir,
            overrides=chain_filters,
            directions=directions,
            match_mode=match_mode,
        )
        analysis_failed = analysis_failed or status != 0
    except Exception:
        logging.exception(
            "Message chain analysis error for %s",
            input_dir.name,
        )
        analysis_failed = True

    try:
        status = analysis_bsm_gps.run_bsm_gps_analysis(
            input_dir=input_dir,
            results_dir=results_dir,
            directions=directions,
            match_mode=match_mode,
        )
        analysis_failed = analysis_failed or status != 0
    except Exception:
        logging.exception(
            "BSM GPS analysis error for %s",
            input_dir.name,
        )
        analysis_failed = True

    try:
        status = analysis_csv.run_csv_analysis(
            input_dir=input_dir,
            results_dir=results_dir,
        )
        analysis_failed = analysis_failed or status != 0
    except Exception:
        logging.exception(
            "Unhandled CSV analysis error for %s",
            input_dir.name,
        )
        analysis_failed = True

    return analysis_failed


def main() -> int:
    """Analyze every run found under the input directory."""
    args = parse_arguments()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    # Find run folders
    try:
        run_directories, results_root = discover_runs(args.input_dir)
    except (FileNotFoundError, OSError) as error:
        logging.error("Unable to find input runs: %s", error)
        return 1

    chain_filters = analysis_message_chain.ChainFilters(
        dut1_dst=set(args.dut1_dst) if args.dut1_dst else None,
        proxy1_src=set(args.proxy1_src) if args.proxy1_src else None,
        dut2_src=set(args.dut2_src) if args.dut2_src else None,
        dut2_dst=set(args.dut2_dst) if args.dut2_dst else None,
        proxy2_src=set(args.proxy2_src) if args.proxy2_src else None,
        dut1_src=set(args.dut1_src) if args.dut1_src else None,
    )
    directions = DIRECTIONS if args.direction == "both" else (args.direction,)

    run_results: list[dict[str, str]] = []
    any_run_failed = False

    # Analyze and write summary for each run
    for run_dir in run_directories:
        run_results_dir = results_root / run_dir.name

        analysis_failed = analyze_run(
            input_dir=run_dir,
            results_dir=run_results_dir,
            chain_filters=chain_filters,
            directions=directions,
            match_mode=args.match_mode,
        )

        summary = read_run_summary_files(run_results_dir)
        run_result, failure_reason = get_run_result(
            summary=summary,
            analysis_failed=analysis_failed,
        )

        try:
            save_run_summary(
                run_dir=run_dir,
                results_dir=run_results_dir,
                run_result=run_result,
                failure_reason=failure_reason,
            )
        except Exception:
            logging.exception(
                "Failed to write summary for %s",
                run_dir.name,
            )
            run_result = "FAIL"
            failure_reason = "SUMMARY_ERROR"

        run_results.append(
            {
                "run_name": run_dir.name,
                "run_result": run_result,
                "failure_reason": failure_reason,
            }
        )

        if run_result == "FAIL":
            any_run_failed = True

    try:
        summary_file = write_total_summary(
            results_root=results_root,
            run_results=run_results,
        )
        print(
            "[✓] Analysis complete. "
            f"Summary saved to: {summary_file}"
        )
    except Exception:
        logging.exception("Failed to write the total summary")
        return 1

    failed_runs = sum(
        result["run_result"] == "FAIL"
        for result in run_results
    )

    if failed_runs:
        logging.warning(
            "%d of %d run(s) failed.",
            failed_runs,
            len(run_directories),
        )

    return 1 if any_run_failed else 0


if __name__ == "__main__":
    sys.exit(main())