#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
"""
3-Way Comparison Test: Baseline vs GEAK vs Ultra GEMM A16W16
============================================================

This script tests correctness and benchmarks performance of:
1. Baseline: gemm_a16w16 from aiter.ops.triton.gemm_a16w16
2. GEAK: geak_oe_gemm_a16w16 (autotuned version)
3. Ultra: ultra_gemm_a16w16 (optimized with cache eviction policies)
"""

import os
import sys
import random
import csv

import numpy as np
import torch
import triton

# Add project to path
sys.path.insert(0, '/root/Kernel/aiter')

# Import baseline
from aiter.ops.triton.gemm_a16w16 import gemm_a16w16 as baseline_gemm_a16w16

# Import Ultra version
from aiter.ops.triton.ultra_gemm_a16w16 import ultra_gemm_a16w16

# Try importing GEAK version (may fail if tb_eval not available)
GEAK_AVAILABLE = False
try:
    from aiter.ops.triton.geak_oe_gemm_a16w16 import gemm_a16w16 as geak_gemm_a16w16
    GEAK_AVAILABLE = True
except (ImportError, ModuleNotFoundError) as e:
    print(f"Warning: GEAK version not available: {e}")
    print("Will run 2-way comparison (baseline vs ultra)")


def set_seed(seed: int = 42) -> None:
    """Set random seed for reproducibility."""
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed(seed)
        torch.cuda.manual_seed_all(seed)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False
    os.environ['PYTHONHASHSEED'] = str(seed)


def benchmark_fn(fn, warmup=25, rep=100):
    """Simple benchmark function."""
    # Warmup
    for _ in range(warmup):
        fn()
    torch.cuda.synchronize()
    
    # Measure
    start = torch.cuda.Event(enable_timing=True)
    end = torch.cuda.Event(enable_timing=True)
    
    start.record()
    for _ in range(rep):
        fn()
    end.record()
    torch.cuda.synchronize()
    
    return start.elapsed_time(end) / rep


def calculate_tflops(M, N, K, ms):
    """Calculate TFLOPS for GEMM operation."""
    flops = 2 * M * N * K
    tflops = flops / (ms / 1000) / 1e12
    return tflops


def calculate_gbps(M, N, K, dtype, ms):
    """Calculate GB/s for GEMM operation."""
    bytes_per_element = torch.tensor([], dtype=dtype).element_size()
    total_bytes = (M * K + K * N + M * N) * bytes_per_element
    gbps = total_bytes / (ms / 1000) / 1e9
    return gbps


def test_correctness():
    """Test correctness of all implementations."""
    print("\n" + "=" * 70)
    print("CORRECTNESS TESTS")
    print("=" * 70)
    
    test_cases = [
        # (M, N, K, dtype, use_bias)
        (128, 32, 8192, torch.bfloat16, False),
        (64, 256, 5120, torch.bfloat16, False),
        (512, 512, 512, torch.bfloat16, False),
        (1024, 1024, 1024, torch.bfloat16, False),
        (512, 512, 512, torch.float16, False),
        (1024, 1024, 1024, torch.bfloat16, True),
        (256, 256, 256, torch.float16, True),
    ]
    
    all_passed = True
    
    for M, N, K, dtype, use_bias in test_cases:
        set_seed()
        
        x = torch.randn(M, K, device='cuda', dtype=dtype)
        w = torch.randn(N, K, device='cuda', dtype=dtype)
        bias = torch.randn(N, device='cuda', dtype=dtype) if use_bias else None
        
        # PyTorch reference
        y_ref = torch.matmul(x, w.T)
        if use_bias:
            y_ref = y_ref + bias
        
        # Baseline
        y_baseline = baseline_gemm_a16w16(x.clone(), w.clone(), bias=bias, dtype=dtype)
        
        # Ultra
        y_ultra = ultra_gemm_a16w16(x.clone(), w.clone(), bias=bias, dtype=dtype)
        
        # GEAK (if available)
        if GEAK_AVAILABLE:
            y_geak = geak_gemm_a16w16(x.clone(), w.clone(), bias=bias, dtype=dtype)
        
        # Check correctness
        try:
            torch.testing.assert_close(y_baseline, y_ref, rtol=1e-2, atol=1e-2)
            torch.testing.assert_close(y_ultra, y_ref, rtol=1e-2, atol=1e-2)
            if GEAK_AVAILABLE:
                torch.testing.assert_close(y_geak, y_ref, rtol=1e-2, atol=1e-2)
            
            status = "PASS"
        except AssertionError as e:
            status = f"FAIL: {e}"
            all_passed = False
        
        dtype_str = "bf16" if dtype == torch.bfloat16 else "fp16"
        bias_str = "bias" if use_bias else "no_bias"
        print(f"  [{status}] M={M}, N={N}, K={K}, {dtype_str}, {bias_str}")
    
    print("\n" + "-" * 70)
    if all_passed:
        print("All correctness tests PASSED!")
    else:
        print("Some correctness tests FAILED!")
    print("-" * 70)
    
    return all_passed


def run_benchmarks():
    """Run comprehensive benchmarks."""
    print("\n" + "=" * 70)
    print("PERFORMANCE BENCHMARKS")
    print("=" * 70)
    
    benchmark_cases = [
        # (M, N, K, dtype, use_bias)
        (128, 32, 8192, torch.bfloat16, False),
        (64, 256, 5120, torch.bfloat16, False),
        (512, 512, 512, torch.bfloat16, False),
        (1024, 1024, 1024, torch.bfloat16, False),
        (2048, 2048, 2048, torch.bfloat16, False),
        (4096, 4096, 4096, torch.bfloat16, False),
        (1024, 1024, 1024, torch.float16, False),
        (2048, 2048, 2048, torch.float16, False),
        (1024, 4096, 4096, torch.bfloat16, False),  # Rectangular
        (4096, 1024, 4096, torch.bfloat16, False),  # Rectangular
    ]
    
    results = []
    
    for M, N, K, dtype, use_bias in benchmark_cases:
        set_seed()
        
        x = torch.randn(M, K, device='cuda', dtype=dtype)
        w = torch.randn(N, K, device='cuda', dtype=dtype)
        bias = torch.randn(N, device='cuda', dtype=dtype) if use_bias else None
        
        dtype_str = "bf16" if dtype == torch.bfloat16 else "fp16"
        
        # Benchmark baseline
        baseline_ms = benchmark_fn(lambda: baseline_gemm_a16w16(x, w, bias=bias, dtype=dtype))
        baseline_tflops = calculate_tflops(M, N, K, baseline_ms)
        
        # Benchmark ultra
        ultra_ms = benchmark_fn(lambda: ultra_gemm_a16w16(x, w, bias=bias, dtype=dtype))
        ultra_tflops = calculate_tflops(M, N, K, ultra_ms)
        
        # Benchmark GEAK (if available)
        if GEAK_AVAILABLE:
            geak_ms = benchmark_fn(lambda: geak_gemm_a16w16(x, w, bias=bias, dtype=dtype))
            geak_tflops = calculate_tflops(M, N, K, geak_ms)
        else:
            geak_ms = float('inf')
            geak_tflops = 0.0
        
        # Calculate speedups
        speedup_vs_baseline = baseline_ms / ultra_ms
        speedup_vs_geak = geak_ms / ultra_ms if GEAK_AVAILABLE else 1.0
        
        result = {
            'M': M,
            'N': N,
            'K': K,
            'dtype': dtype_str,
            'use_bias': use_bias,
            'baseline_ms': baseline_ms,
            'baseline_tflops': baseline_tflops,
            'ultra_ms': ultra_ms,
            'ultra_tflops': ultra_tflops,
            'speedup_vs_baseline': speedup_vs_baseline,
        }
        
        if GEAK_AVAILABLE:
            result['geak_ms'] = geak_ms
            result['geak_tflops'] = geak_tflops
            result['speedup_vs_geak'] = speedup_vs_geak
        
        results.append(result)
        
        # Print result
        print(f"\nM={M}, N={N}, K={K}, {dtype_str}, bias={use_bias}")
        print(f"  Baseline:  {baseline_ms:.4f}ms, {baseline_tflops:.2f} TFLOPS")
        if GEAK_AVAILABLE:
            print(f"  GEAK:      {geak_ms:.4f}ms, {geak_tflops:.2f} TFLOPS")
        print(f"  Ultra:     {ultra_ms:.4f}ms, {ultra_tflops:.2f} TFLOPS")
        print(f"  Speedup vs Baseline: {speedup_vs_baseline:.3f}x")
        if GEAK_AVAILABLE:
            print(f"  Speedup vs GEAK:     {speedup_vs_geak:.3f}x")
    
    return results


def print_summary(results):
    """Print summary of benchmark results."""
    print("\n" + "=" * 70)
    print("BENCHMARK SUMMARY")
    print("=" * 70)
    
    # Print table header
    if GEAK_AVAILABLE:
        header = f"{'M':>6} {'N':>6} {'K':>6} {'dtype':>6} | {'Baseline':>10} {'GEAK':>10} {'Ultra':>10} | {'vs Base':>8} {'vs GEAK':>8}"
        print(header)
        print("-" * 90)
    else:
        header = f"{'M':>6} {'N':>6} {'K':>6} {'dtype':>6} | {'Baseline':>10} {'Ultra':>10} | {'vs Base':>8}"
        print(header)
        print("-" * 70)
    
    for r in results:
        if GEAK_AVAILABLE:
            row = f"{r['M']:>6} {r['N']:>6} {r['K']:>6} {r['dtype']:>6} | " \
                  f"{r['baseline_ms']:>9.3f}ms {r['geak_ms']:>9.3f}ms {r['ultra_ms']:>9.3f}ms | " \
                  f"{r['speedup_vs_baseline']:>7.3f}x {r['speedup_vs_geak']:>7.3f}x"
        else:
            row = f"{r['M']:>6} {r['N']:>6} {r['K']:>6} {r['dtype']:>6} | " \
                  f"{r['baseline_ms']:>9.3f}ms {r['ultra_ms']:>9.3f}ms | " \
                  f"{r['speedup_vs_baseline']:>7.3f}x"
        print(row)
    
    # Calculate averages
    avg_speedup_base = sum(r['speedup_vs_baseline'] for r in results) / len(results)
    max_speedup_base = max(r['speedup_vs_baseline'] for r in results)
    min_speedup_base = min(r['speedup_vs_baseline'] for r in results)
    
    print("\n" + "-" * 70)
    print(f"Average Speedup vs Baseline: {avg_speedup_base:.3f}x")
    print(f"Max Speedup vs Baseline:     {max_speedup_base:.3f}x")
    print(f"Min Speedup vs Baseline:     {min_speedup_base:.3f}x")
    
    if GEAK_AVAILABLE:
        avg_speedup_geak = sum(r['speedup_vs_geak'] for r in results) / len(results)
        max_speedup_geak = max(r['speedup_vs_geak'] for r in results)
        min_speedup_geak = min(r['speedup_vs_geak'] for r in results)
        print(f"\nAverage Speedup vs GEAK:     {avg_speedup_geak:.3f}x")
        print(f"Max Speedup vs GEAK:         {max_speedup_geak:.3f}x")
        print(f"Min Speedup vs GEAK:         {min_speedup_geak:.3f}x")
    
    print("=" * 70)


def save_csv(results, filepath):
    """Save results to CSV file."""
    os.makedirs(os.path.dirname(filepath), exist_ok=True)
    
    if GEAK_AVAILABLE:
        fieldnames = ['M', 'N', 'K', 'dtype', 'use_bias', 
                      'baseline_ms', 'baseline_tflops', 
                      'geak_ms', 'geak_tflops',
                      'ultra_ms', 'ultra_tflops', 
                      'speedup_vs_baseline', 'speedup_vs_geak']
    else:
        fieldnames = ['M', 'N', 'K', 'dtype', 'use_bias', 
                      'baseline_ms', 'baseline_tflops', 
                      'ultra_ms', 'ultra_tflops', 
                      'speedup_vs_baseline']
    
    with open(filepath, 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in results:
            # Filter to only include the fields we want
            row = {k: r[k] for k in fieldnames if k in r}
            writer.writerow(row)
    
    print(f"\nResults saved to: {filepath}")


def main():
    print("=" * 70)
    print("GEMM A16W16 3-Way Comparison: Baseline vs GEAK vs Ultra")
    print("=" * 70)
    
    if not torch.cuda.is_available():
        print("CUDA not available!")
        sys.exit(1)
    
    print(f"Device: {torch.cuda.get_device_name(0)}")
    print(f"GEAK Available: {GEAK_AVAILABLE}")
    
    # Run correctness tests
    correctness_passed = test_correctness()
    
    if not correctness_passed:
        print("\nSkipping benchmarks due to correctness failures.")
        sys.exit(1)
    
    # Run benchmarks
    results = run_benchmarks()
    
    # Print summary
    print_summary(results)
    
    # Save to CSV
    csv_path = '/root/Kernel/aiter/benchmark_results/ultra_gemm_a16w16_benchmark.csv'
    save_csv(results, csv_path)
    
    print("\nDone!")


if __name__ == "__main__":
    main()


