#!/usr/bin/env python3
"""
Plot Quant MOE Kernel Speedup Comparison

Generates a bar chart showing speedup of optimized vs original quant_moe kernels
across different tensor configurations.
Style matches moe_speedup_comparison.png and e2e_moe_speedup_comparison.png
"""

import matplotlib.pyplot as plt
import numpy as np

# Data from benchmark results for downcast_to_static_fp8 kernel
configs = [
    "32x64",
    "64x128",
    "128x256",
    "256x512",
    "512x1024",
    "1024x2048",
    "2048x4096",
    "4096x8192",
    "128x7168",
    "256x14336",
    "512x7168",
    "1024x14336",
]

original_latency = [37.68, 37.69, 37.71, 38.16, 38.36, 37.93, 42.01, 73.26, 38.24, 43.40, 44.16, 50.77]
optimized_latency = [31.99, 32.11, 31.87, 31.75, 32.10, 32.36, 36.37, 66.93, 32.09, 33.40, 33.04, 44.65]

speedups = [orig / opt for orig, opt in zip(original_latency, optimized_latency)]

# Create figure with custom styling
plt.style.use('seaborn-v0_8-whitegrid')
fig, ax = plt.subplots(figsize=(14, 8))

# Color scheme - gradient based on speedup magnitude
colors = []
for s in speedups:
    if s >= 1.25:
        colors.append('#27ae60')  # Strong green
    elif s >= 1.15:
        colors.append('#2ecc71')  # Light green
    elif s >= 1.0:
        colors.append('#82e0aa')  # Very light green
    else:
        colors.append('#e74c3c')  # Red

x = np.arange(len(configs))
bars = ax.bar(x, speedups, color=colors, edgecolor='black', linewidth=1.5, alpha=0.9, width=0.7)

# Add value labels on bars
for bar, speedup in zip(bars, speedups):
    height = bar.get_height()
    ax.annotate(f'{speedup:.2f}x',
                xy=(bar.get_x() + bar.get_width() / 2, height),
                xytext=(0, 5),
                textcoords="offset points",
                ha='center', va='bottom',
                fontsize=11, fontweight='bold', color='#2c3e50')

# Add baseline at 1.0
ax.axhline(y=1.0, color='#34495e', linestyle='--', linewidth=2.5, label='Baseline (1.0x)', alpha=0.8)

# Add average speedup line
avg_speedup = np.mean(speedups)
ax.axhline(y=avg_speedup, color='#3498db', linestyle='-', linewidth=2.5, 
           label=f'Average Speedup ({avg_speedup:.2f}x)', alpha=0.9)

# Styling
ax.set_xlabel('Tensor Shape (M x N)', fontsize=14, fontweight='bold')
ax.set_ylabel('Speedup (Original / Optimized)', fontsize=14, fontweight='bold')
ax.set_xticks(x)
ax.set_xticklabels(configs, fontsize=10, rotation=45, ha='right')
ax.set_ylim(0.9, 1.5)

# Title
fig.suptitle('Quant MOE Kernel Optimization: downcast_to_static_fp8_optimized', 
             fontsize=18, fontweight='bold', y=0.98)
ax.set_title('Speedup Comparison Across Different Tensor Sizes\n'
             '(bfloat16 → FP8, AMD Instinct MI300X)', fontsize=12, style='italic', pad=15)

# Legend
ax.legend(loc='upper right', fontsize=12, framealpha=0.95)

# Grid styling
ax.yaxis.grid(True, linestyle='-', alpha=0.5)
ax.set_axisbelow(True)

# Add best speedup annotation
max_idx = np.argmax(speedups)
ax.annotate(f'Best: {speedups[max_idx]:.2f}x',
            xy=(max_idx, speedups[max_idx]),
            xytext=(max_idx - 1.5, speedups[max_idx] + 0.08),
            arrowprops=dict(arrowstyle='->', color='#27ae60', lw=2),
            fontsize=13, fontweight='bold', color='#27ae60')

# Add color legend explanation
ax.text(0.02, 0.02, '■ Dark Green: >1.25x  ■ Green: 1.15-1.25x  ■ Light Green: 1.0-1.15x', 
        transform=ax.transAxes, fontsize=10,
        bbox=dict(boxstyle='round', facecolor='white', alpha=0.9))

plt.tight_layout()

# Save figures
output_png = '/root/quant_moe_speedup_comparison.png'
output_pdf = '/root/aiter/op_tests/triton_tests/quant/quant_moe_speedup_comparison.pdf'
output_png2 = '/root/aiter/op_tests/triton_tests/quant/quant_moe_speedup_comparison.png'

plt.savefig(output_png, dpi=150, bbox_inches='tight', facecolor='white', edgecolor='none')
plt.savefig(output_png2, dpi=150, bbox_inches='tight', facecolor='white', edgecolor='none')
plt.savefig(output_pdf, bbox_inches='tight', facecolor='white', edgecolor='none')

print("Plot saved to:")
print(f"  - {output_png}")
print(f"  - {output_png2}")
print(f"  - {output_pdf}")
print(f"\nResults Summary:")
print(f"  Average Speedup: {avg_speedup:.2f}x")
print(f"  Best Speedup: {max(speedups):.2f}x at shape {configs[max_idx]}")
print(f"  Min Speedup: {min(speedups):.2f}x at shape {configs[np.argmin(speedups)]}")
