import matplotlib.pyplot as plt
import pandas as pd

# 1. Load the CSV file
df = pd.read_csv("/home/humble/distributed-testing/scripts/performance_analysis/hwil_latency_analysis/results/cohda_ubx_signed_2/pcap/full_chain_dut_2_to_dut_1/spdu_repeats.csv")


def parse_semicolon_ts(series):
  timestamps = []
  for val in series.dropna().astype(str):
    for token in val.split(';'):
      token = token.strip()
      if token:
        timestamps.append(float(token))
  return timestamps


# 2. Find global bounds: first transmitted message and last received message
all_tx_times = df['t_dut_2_tx'].dropna().astype(float).tolist()
all_tx_times.extend(parse_semicolon_ts(df['timestamps_dut_2_tx']))
first_tx_time = min(all_tx_times)

all_rx_times = parse_semicolon_ts(df['timestamps_dut_1_rx'])
last_rx_time = max(all_rx_times)
total_span_s = last_rx_time - first_tx_time

# 3. Select the top 10 most duplicated messages by n_dut_1_rx
top_10 = df.sort_values(by='n_dut_1_rx', ascending=False).head(10).copy()
top_10['rel_rx_times_s'] = (
    top_10['timestamps_dut_1_rx']
    .astype(str)
    .apply(
        lambda x: [
            float(ts.strip()) - first_tx_time
            for ts in x.split(';')
            if ts.strip()
        ]
    )
)

# 4. Plot relative receipt time (seconds) on X-axis and top 10 messages on Y-axis
fig, ax = plt.subplots(figsize=(12, 7))

# Reverse so the #1 most duplicated message sits at the top of the Y-axis
top_10_plot = top_10.iloc[::-1].reset_index(drop=True)
colors = plt.cm.tab10.colors
y_labels = []

for idx, row in top_10_plot.iterrows():
  rel_times = row['rel_rx_times_s']
  y_vals = [idx] * len(rel_times)

  ax.plot(
      rel_times,
      y_vals,
      marker='o',
      linestyle='-',
      linewidth=1.5,
      markersize=7,
      color=colors[idx % len(colors)],
  )

  rank = len(top_10_plot) - idx
  y_labels.append(f"#{rank}: {row['signature'][:10]}... (n={row['n_dut_1_rx']})")

# 5. Configure X-axis from first transmitted message (0 s) to last received message
ax.set_yticks(range(len(top_10_plot)))
ax.set_yticklabels(y_labels)
ax.set_xlim(0, total_span_s)
ax.set_xlabel('Relative Time from First TX to Last RX (s)')
ax.set_ylabel('Top 10 Most Duplicated Messages (by n_dut_1_rx)')
ax.set_title(
    'Relative Receipt Times of Top 10 Duplicated Messages '
    f'(Window: 0.000 s to {total_span_s:.3f} s)'
)
ax.grid(True, axis='x', linestyle='--', alpha=0.6)

plt.tight_layout()
plt.show()