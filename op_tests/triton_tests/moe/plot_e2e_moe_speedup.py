#!/usr/bin/env python3
"""
Plot E2E MoE Kernel Speedup Comparison

Generates a bar chart showing speedup of optimized vs original e2e_moe kernel
across different batch size configurations.
"""

import matplotlib.pyplot as plt
import numpy as np

# Data from benchmark results for e2e_moe kernel
# Configuration: N=14336, K=4096, top_k=2, E=8, dtype=bfloat16
configs = [
    "M=16\ntop_k=2\nE=8",
    "M=32\ntop_k=2\nE=8",
    "M=64\ntop_k=2\nE=8",
    "M=128\ntop_k=2\nE=8",
]

original_latency = [0.6490, 0.7803, 1.1188, 1.7189]
optimized_latency = [0.6050, 0.6997, 1.0372, 1.6963]

speedups = [orig / opt for orig, opt in zip(original_latency, optimized_latency)]

# Create figure with custom styling
plt.style.use('seaborn-v0_8-whitegrid')
fig, ax = plt.subplots(figsize=(14, 8))

# Color scheme - gradient based on speedup magnitude
colors = []
for s in speedups:
    if s >= 1.10:
        colors.append('#27ae60')  # Strong green
    elif s >= 1.05:
        colors.append('#2ecc71')  # Light green
    elif s >= 1.0:
        colors.append('#82e0aa')  # Very light green
    else:
        colors.append('#e74c3c')  # Red

x = np.arange(len(configs))
bars = ax.bar(x, speedups, color=colors, edgecolor='black', linewidth=1.5, alpha=0.9, width=0.6)

# Add value labels on bars
for bar, speedup in zip(bars, speedups):
    height = bar.get_height()
    ax.annotate(f'{speedup:.2f}x',
                xy=(bar.get_x() + bar.get_width() / 2, height),
                xytext=(0, 8),
                textcoords="offset points",
                ha='center', va='bottom',
                fontsize=14, fontweight='bold', color='#2c3e50')

# Add baseline at 1.0
ax.axhline(y=1.0, color='#34495e', linestyle='--', linewidth=2.5, label='Baseline (1.0x)', alpha=0.8)

# Add average speedup line
avg_speedup = np.mean(speedups)
ax.axhline(y=avg_speedup, color='#3498db', linestyle='-', linewidth=2.5, 
           label=f'Average Speedup ({avg_speedup:.2f}x)', alpha=0.9)

# Styling
ax.set_xlabel('Configuration', fontsize=14, fontweight='bold')
ax.set_ylabel('Speedup (Original / Optimized)', fontsize=14, fontweight='bold')
ax.set_xticks(x)
ax.set_xticklabels(configs, fontsize=12)
ax.set_ylim(0.95, 1.20)

# Title
fig.suptitle('E2E MoE Kernel Optimization: e2e_moe_kernel_optimized', 
             fontsize=18, fontweight='bold', y=0.98)
ax.set_title('Speedup Comparison Across Different Batch Sizes\n'
             '(N=14336, K=4096, bfloat16, AMD MI300X)', fontsize=12, style='italic', pad=15)

# Legend
ax.legend(loc='upper right', fontsize=12, framealpha=0.95)

# Grid styling
ax.yaxis.grid(True, linestyle='-', alpha=0.5)
ax.set_axisbelow(True)

# Add best speedup annotation
max_idx = np.argmax(speedups)
ax.annotate(f'Best: {speedups[max_idx]:.2f}x',
            xy=(max_idx, speedups[max_idx]),
            xytext=(max_idx + 0.5, speedups[max_idx] + 0.04),
            arrowprops=dict(arrowstyle='->', color='#27ae60', lw=2),
            fontsize=13, fontweight='bold', color='#27ae60')

# Add color legend explanation
ax.text(0.02, 0.02, '■ Green: Speedup (>1.0x)  ■ Red: Slowdown (<1.0x)', 
        transform=ax.transAxes, fontsize=11,
        bbox=dict(boxstyle='round', facecolor='white', alpha=0.9))

plt.tight_layout()

# Save figures
output_png = '/root/e2e_moe_speedup_comparison.png'
output_pdf = '/root/aiter/op_tests/triton_tests/moe/e2e_moe_speedup_comparison.pdf'

plt.savefig(output_png, dpi=150, bbox_inches='tight', facecolor='white', edgecolor='none')
plt.savefig(output_pdf, bbox_inches='tight', facecolor='white', edgecolor='none')

print("Plot saved to:")
print(f"  - {output_png}")
print(f"  - {output_pdf}")
print(f"\nResults Summary:")
print(f"  Average Speedup: {avg_speedup:.2f}x")
print(f"  Best Speedup: {max(speedups):.2f}x at {configs[max_idx].replace(chr(10), ', ')}")
