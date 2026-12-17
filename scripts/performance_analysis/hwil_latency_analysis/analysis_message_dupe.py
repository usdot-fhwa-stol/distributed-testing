import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


def plot_duplicate_histogram(csv_path, output_image=None):
    # Load the CSV dataset
    df = pd.read_csv(csv_path)

    # Calculate relative time in seconds from the first transmitted message
    start_time = df["t_dut_2_tx"].min()
    df["rel_time"] = df["t_dut_2_tx"] - start_time

    # Calculate the number of duplicates per message.
    # Since n_dut_2_tx is 1 (original message) and n_dut_1_rx is total received,
    # duplicates = total received - 1. (Clipped at 0 in case of packet loss).
    df["duplicates"] = (df["n_dut_1_rx"] - 1).clip(lower=0)

    # Create 5-second bin edges covering the entire time range
    max_time = df["rel_time"].max()
    bins = np.arange(0, np.ceil(max_time / 5.0) * 5 + 5, 5)

    # Set up the plot
    fig, ax = plt.subplots(figsize=(10, 6))

    # Plot histogram weighted by the duplicate count per message
    counts, bin_edges, patches = ax.hist(
        df["rel_time"],
        bins=bins,
        weights=df["duplicates"],
        edgecolor="black",
        color="#2b5c8f",
        alpha=0.85,
    )

    # Add value labels on top of each bar
    for count, patch in zip(counts, patches):
        if count > 0:
            ax.annotate(
                f"{int(count)}",
                xy=(patch.get_x() + patch.get_width() / 2, count),
                xytext=(0, 4),
                textcoords="offset points",
                ha="center",
                va="bottom",
                fontsize=9,
                fontweight="bold",
            )

    # Formatting and labels
    ax.set_title(
        "Message Duplications per 5-Second Interval", fontsize=14, pad=12
    )
    ax.set_xlabel("Time Elapsed (seconds)", fontsize=12)
    ax.set_ylabel("Number of Duplicate Messages", fontsize=12)
    ax.set_xticks(bins)
    ax.grid(axis="y", linestyle="--", alpha=0.6)

    # Ensure y-axis leaves room for bar labels
    ax.set_ylim(0, max(counts) * 1.15 if len(counts) > 0 else 1)

    plt.tight_layout()

    if output_image:
        plt.savefig(output_image, dpi=300)
        print(f"Plot saved to {output_image}")
    else:
        plt.show()


if __name__ == "__main__":
    # Replace 'messages.csv' with the path to your actual CSV file
    #plot_duplicate_histogram("/home/humble/distributed-testing/scripts/performance_analysis/hwil_latency_analysis/results/cohda_ubx_signed_6/pcap/full_chain_dut_2_to_dut_1/spdu_repeats.csv")
    plot_duplicate_histogram("/home/humble/distributed-testing/scripts/performance_analysis/hwil_latency_analysis/results/cohda_ubx_signed_2/pcap/full_chain_dut_2_to_dut_1/spdu_repeats.csv")