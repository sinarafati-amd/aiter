#!/usr/bin/env python3
"""
Plot MoE Kernel Speedup Comparison

Generates a bar chart showing speedup of optimized vs original kernel
across different configurations.
"""

import matplotlib.pyplot as plt
import numpy as np

# Data from benchmark results
configs = [
    "M=1\ntop_k=2\nE=8",
    "M=4\ntop_k=2\nE=8",
    "M=8\ntop_k=2\nE=8",
    "M=16\ntop_k=2\nE=8",
    "M=32\ntop_k=2\nE=8",
    "M=64\ntop_k=2\nE=8",
    "M=128\ntop_k=2\nE=8",
    "M=256\ntop_k=2\nE=8",
    "M=32\ntop_k=4\nE=16",
    "M=32\ntop_k=6\nE=64",
]

original_latency = [0.1061, 0.2982, 0.2856, 0.3703, 0.3455, 0.3691, 0.3550, 0.4076, 0.5835, 2.1196]
optimized_latency = [0.0957, 0.2535, 0.2506, 0.3157, 0.2947, 0.3713, 0.3593, 0.4581, 0.5486, 2.0515]

speedups = [orig / opt for orig, opt in zip(original_latency, optimized_latency)]

# Create figure with custom styling
plt.style.use('seaborn-v0_8-whitegrid')
fig, ax = plt.subplots(figsize=(14, 8))

# Color scheme - green for speedup > 1, red for slowdown
colors = ['#2ecc71' if s >= 1.0 else '#e74c3c' for s in speedups]

# Create bar chart
x = np.arange(len(configs))
bars = ax.bar(x, speedups, color=colors, edgecolor='black', linewidth=1.2, alpha=0.85)

# Add value labels on bars
for bar, speedup in zip(bars, speedups):
    height = bar.get_height()
    label_color = 'white' if speedup >= 1.05 else 'black'
    ax.annotate(f'{speedup:.2f}x',
                xy=(bar.get_x() + bar.get_width() / 2, height),
                xytext=(0, 5),
                textcoords="offset points",
                ha='center', va='bottom',
                fontsize=11, fontweight='bold', color='black')

# Add baseline at 1.0
ax.axhline(y=1.0, color='#34495e', linestyle='--', linewidth=2, label='Baseline (1.0x)')

# Add average speedup line
avg_speedup = np.mean(speedups)
ax.axhline(y=avg_speedup, color='#3498db', linestyle='-', linewidth=2, 
           label=f'Average Speedup ({avg_speedup:.2f}x)')

# Styling
ax.set_xlabel('Configuration', fontsize=14, fontweight='bold')
ax.set_ylabel('Speedup (Original / Optimized)', fontsize=14, fontweight='bold')
ax.set_xticks(x)
ax.set_xticklabels(configs, fontsize=10)
ax.set_ylim(0.8, 1.3)

# Title with kernel name
fig.suptitle('Fused MoE Kernel Optimization: _fused_moe_kernel_optimized', 
             fontsize=16, fontweight='bold', y=0.98)
ax.set_title('Speedup Comparison Across Different Batch Sizes and Expert Configurations\n'
             '(N=14336, K=4096, bfloat16)', fontsize=12, style='italic', pad=10)

# Legend
ax.legend(loc='upper right', fontsize=11)

# Add annotation for best speedup
max_idx = np.argmax(speedups)
ax.annotate(f'Best: {speedups[max_idx]:.2f}x',
            xy=(max_idx, speedups[max_idx]),
            xytext=(max_idx + 0.5, speedups[max_idx] + 0.08),
            arrowprops=dict(arrowstyle='->', color='#2c3e50'),
            fontsize=12, fontweight='bold', color='#27ae60')

# Grid styling
ax.yaxis.grid(True, linestyle='-', alpha=0.7)
ax.set_axisbelow(True)

# Add color legend explanation
ax.text(0.02, 0.02, '■ Green: Speedup (>1.0x)  ■ Red: Slowdown (<1.0x)', 
        transform=ax.transAxes, fontsize=10,
        bbox=dict(boxstyle='round', facecolor='white', alpha=0.8))

plt.tight_layout()
plt.savefig('/root/aiter/op_tests/triton_tests/moe/moe_speedup_comparison.png', 
            dpi=150, bbox_inches='tight', facecolor='white', edgecolor='none')
plt.savefig('/root/aiter/op_tests/triton_tests/moe/moe_speedup_comparison.pdf', 
            bbox_inches='tight', facecolor='white', edgecolor='none')

print("Plot saved to:")
print("  - /root/aiter/op_tests/triton_tests/moe/moe_speedup_comparison.png")
print("  - /root/aiter/op_tests/triton_tests/moe/moe_speedup_comparison.pdf")
print(f"\nAverage Speedup: {avg_speedup:.2f}x")
print(f"Best Speedup: {max(speedups):.2f}x at {configs[max_idx].replace(chr(10), ', ')}")


