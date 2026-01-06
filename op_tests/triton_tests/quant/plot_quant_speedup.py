#!/usr/bin/env python3
"""
Plot Quantization Kernel Speedup Comparison

Generates a bar chart showing speedup of optimized vs original quant kernels
across different configurations.
"""

import matplotlib.pyplot as plt
import numpy as np

# Data from benchmark results
# Static Per-Tensor Quantization (FP8)
static_configs = [
    "128×128",
    "256×256",
    "512×512",
    "1024×1024",
    "2048×2048",
    "4096×4096",
    "128×7168",
    "256×14336",
]
static_original = [30.67, 28.28, 28.96, 28.21, 28.73, 31.53, 28.13, 28.12]
static_optimized = [29.32, 26.89, 26.64, 26.68, 26.90, 32.85, 26.95, 26.90]
static_speedups = [orig / opt for orig, opt in zip(static_original, static_optimized)]

# Dynamic Per-Token Quantization (FP8)
token_configs = [
    "128×128",
    "256×256",
    "512×512",
    "1024×1024",
    "2048×2048",
    "4096×4096",
    "128×7168",
    "256×14336",
]
token_original = [38.13, 37.95, 38.73, 44.37, 39.13, 40.24, 39.19, 38.82]
token_optimized = [42.45, 39.09, 38.59, 39.72, 39.15, 39.59, 39.17, 38.58]
token_speedups = [orig / opt for orig, opt in zip(token_original, token_optimized)]

# Dynamic MXFP4 Quantization
mxfp4_configs = [
    "128×128",
    "256×256",
    "512×512",
    "1024×1024",
    "2048×2048",
    "4096×4096",
    "128×7168",
    "256×14336",
]
mxfp4_original = [48.41, 48.04, 49.09, 49.22, 46.51, 52.11, 45.39, 49.56]
mxfp4_optimized = [48.72, 47.86, 49.52, 48.99, 45.43, 52.22, 46.60, 46.54]
mxfp4_speedups = [orig / opt for orig, opt in zip(mxfp4_original, mxfp4_optimized)]

# Create figure with 3 subplots
plt.style.use('seaborn-v0_8-whitegrid')
fig, axes = plt.subplots(1, 3, figsize=(18, 7))

def get_color(s):
    if s >= 1.10:
        return '#27ae60'  # Strong green
    elif s >= 1.05:
        return '#2ecc71'  # Light green
    elif s >= 1.0:
        return '#82e0aa'  # Very light green
    else:
        return '#e74c3c'  # Red

def plot_speedup(ax, configs, speedups, title, subtitle):
    colors = [get_color(s) for s in speedups]
    x = np.arange(len(configs))
    bars = ax.bar(x, speedups, color=colors, edgecolor='black', linewidth=1.2, alpha=0.9, width=0.65)
    
    # Add value labels
    for bar, speedup in zip(bars, speedups):
        height = bar.get_height()
        ax.annotate(f'{speedup:.2f}x',
                    xy=(bar.get_x() + bar.get_width() / 2, height),
                    xytext=(0, 5),
                    textcoords="offset points",
                    ha='center', va='bottom',
                    fontsize=9, fontweight='bold', color='#2c3e50')
    
    # Baseline
    ax.axhline(y=1.0, color='#34495e', linestyle='--', linewidth=2, label='Baseline (1.0x)')
    
    # Average
    avg = np.mean(speedups)
    ax.axhline(y=avg, color='#3498db', linestyle='-', linewidth=2, 
               label=f'Avg ({avg:.2f}x)')
    
    ax.set_xlabel('Matrix Size (M×N)', fontsize=11, fontweight='bold')
    ax.set_ylabel('Speedup', fontsize=11, fontweight='bold')
    ax.set_xticks(x)
    ax.set_xticklabels(configs, fontsize=8, rotation=45, ha='right')
    ax.set_ylim(0.85, 1.20)
    ax.set_title(f'{title}\n{subtitle}', fontsize=11, fontweight='bold', pad=10)
    ax.legend(loc='upper right', fontsize=9)
    ax.yaxis.grid(True, linestyle='-', alpha=0.5)
    ax.set_axisbelow(True)
    
    # Best annotation
    max_idx = np.argmax(speedups)
    if speedups[max_idx] > 1.0:
        ax.annotate(f'Best',
                    xy=(max_idx, speedups[max_idx]),
                    xytext=(max_idx, speedups[max_idx] + 0.03),
                    ha='center', fontsize=8, fontweight='bold', color='#27ae60')
    
    return avg

# Plot each kernel type
avg_static = plot_speedup(axes[0], static_configs, static_speedups, 
                          'Static Per-Tensor Quant', '(FP8, bfloat16 input)')
avg_token = plot_speedup(axes[1], token_configs, token_speedups, 
                         'Dynamic Per-Token Quant', '(FP8, bfloat16 input)')
avg_mxfp4 = plot_speedup(axes[2], mxfp4_configs, mxfp4_speedups, 
                         'Dynamic MXFP4 Quant', '(MXFP4, bfloat16 input)')

# Main title
fig.suptitle('Quantization Kernel Optimization: Speedup Comparison\n'
             'AMD Instinct MI300X | Optimized vs Original Triton Kernels', 
             fontsize=14, fontweight='bold', y=1.02)

# Add color legend at bottom
fig.text(0.5, 0.01, '■ Green: Speedup (>1.0x)    ■ Red: Slowdown (<1.0x)', 
         ha='center', fontsize=10,
         bbox=dict(boxstyle='round', facecolor='white', alpha=0.9, edgecolor='gray'))

plt.tight_layout()

# Save
output_png = '/root/aiter/op_tests/triton_tests/quant/quant_speedup_comparison.png'
output_png_root = '/root/quant_speedup_comparison.png'
output_pdf = '/root/aiter/op_tests/triton_tests/quant/quant_speedup_comparison.pdf'

plt.savefig(output_png, dpi=150, bbox_inches='tight', facecolor='white', edgecolor='none')
plt.savefig(output_png_root, dpi=150, bbox_inches='tight', facecolor='white', edgecolor='none')
plt.savefig(output_pdf, bbox_inches='tight', facecolor='white', edgecolor='none')

print("=" * 60)
print("Quantization Kernel Optimization Results")
print("=" * 60)
print(f"\nPlot saved to:")
print(f"  - {output_png}")
print(f"  - {output_png_root}")
print(f"  - {output_pdf}")
print(f"\nResults Summary:")
print(f"  Static Per-Tensor Quant: Avg {avg_static:.2f}x (Max {max(static_speedups):.2f}x)")
print(f"  Dynamic Per-Token Quant: Avg {avg_token:.2f}x (Max {max(token_speedups):.2f}x)")
print(f"  Dynamic MXFP4 Quant:     Avg {avg_mxfp4:.2f}x (Max {max(mxfp4_speedups):.2f}x)")
all_speedups = static_speedups + token_speedups + mxfp4_speedups
print(f"\n  Overall Average: {np.mean(all_speedups):.2f}x")


