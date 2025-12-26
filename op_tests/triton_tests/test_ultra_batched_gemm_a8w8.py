#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
"""
Test and benchmark script for ultra_batched_gemm_a8w8 optimization.

Compares:
1. Baseline: batched_gemm_a8w8 (original implementation)
2. Ultra: ultra_batched_gemm_a8w8 (optimized implementation)

Usage:
    python test_ultra_batched_gemm_a8w8.py
"""

import torch
import torch.nn.functional as F
import time
import csv
import os


def generate_batched_gemm_a8w8_inputs(B, M, N, K, dtype=torch.bfloat16):
    """Generate test inputs for batched GEMM A8W8."""
    x = torch.randint(-20, 20, (B, M, K), dtype=torch.int8, device="cuda")
    weight = torch.randint(-20, 20, (B, N, K), dtype=torch.int8, device="cuda")
    x_scale = torch.rand([B, M, 1], dtype=torch.float32, device="cuda") + 1e-6
    w_scale = torch.rand([B, 1, N], dtype=torch.float32, device="cuda") + 1e-6
    bias = torch.rand([B, 1, N], dtype=dtype, device="cuda") * 10
    return x, weight, x_scale, w_scale, bias


def run_torch_reference(x, weight, x_scale, w_scale, bias=None, dtype=torch.bfloat16):
    """Run PyTorch reference implementation for correctness check."""
    B = x.size(0)
    M = x.size(1)
    N = weight.size(1)
    out = torch.empty(B, M, N, dtype=torch.bfloat16, device="cuda")
    for b in range(B):
        b_x = F.linear(x[b, :, :].to(torch.float32), weight[b, :, :].to(torch.float32))
        b_scale = torch.matmul(x_scale[b, :, :], w_scale[b, :, :])
        b_out = torch.mul(b_x, b_scale)
        if bias is not None:
            b_out = b_out.to(bias[b, :, :]) + bias[b, :, :]
        out[b, :, :] = b_out
    return out.to(dtype)


def benchmark_kernel(kernel_fn, x, weight, x_scale, w_scale, bias, dtype, warmup=10, runs=50):
    """Benchmark a kernel function."""
    # Warmup
    for _ in range(warmup):
        _ = kernel_fn(x, weight, x_scale, w_scale, bias, dtype)
    
    torch.cuda.synchronize()
    
    # Benchmark
    start_events = [torch.cuda.Event(enable_timing=True) for _ in range(runs)]
    end_events = [torch.cuda.Event(enable_timing=True) for _ in range(runs)]
    
    for i in range(runs):
        start_events[i].record()
        _ = kernel_fn(x, weight, x_scale, w_scale, bias, dtype)
        end_events[i].record()
    
    torch.cuda.synchronize()
    
    times = [start_events[i].elapsed_time(end_events[i]) for i in range(runs)]
    return sum(times) / len(times)  # Return average time in ms


def test_correctness():
    """Test correctness of ultra kernel against baseline and torch reference."""
    from aiter.ops.triton.batched_gemm_a8w8 import batched_gemm_a8w8
    from aiter.ops.triton.ultra_batched_gemm_a8w8 import ultra_batched_gemm_a8w8
    
    print("=" * 70)
    print("CORRECTNESS TESTS")
    print("=" * 70)
    
    test_cases = [
        # (B, M, N, K)
        (4, 64, 128, 256),
        (8, 128, 256, 512),
        (16, 256, 512, 1024),
        (4, 1, 1280, 8192),
        (8, 32, 1280, 8192),
        (16, 128, 8192, 1024),
    ]
    
    all_passed = True
    
    for B, M, N, K in test_cases:
        x, weight, x_scale, w_scale, bias = generate_batched_gemm_a8w8_inputs(B, M, N, K)
        
        # Reference
        ref_output = run_torch_reference(x, weight, x_scale, w_scale, bias)
        
        # Baseline Triton
        baseline_output = batched_gemm_a8w8(x, weight, x_scale, w_scale, bias)
        
        # Ultra Triton
        ultra_output = ultra_batched_gemm_a8w8(x, weight, x_scale, w_scale, bias)
        
        try:
            # Check baseline vs reference
            torch.testing.assert_close(baseline_output, ref_output, atol=0.01, rtol=1e-2)
            # Check ultra vs reference
            torch.testing.assert_close(ultra_output, ref_output, atol=0.01, rtol=1e-2)
            # Check ultra vs baseline
            torch.testing.assert_close(ultra_output, baseline_output, atol=0.01, rtol=1e-2)
            print(f"✓ B={B}, M={M}, N={N}, K={K}: PASSED")
        except AssertionError as e:
            print(f"✗ B={B}, M={M}, N={N}, K={K}: FAILED")
            print(f"  Error: {e}")
            all_passed = False
    
    print()
    if all_passed:
        print("All correctness tests PASSED!")
    else:
        print("Some correctness tests FAILED!")
    print()
    
    return all_passed


def run_benchmarks():
    """Run performance benchmarks comparing baseline and ultra kernels."""
    from aiter.ops.triton.batched_gemm_a8w8 import batched_gemm_a8w8
    from aiter.ops.triton.ultra_batched_gemm_a8w8 import ultra_batched_gemm_a8w8
    
    print("=" * 70)
    print("PERFORMANCE BENCHMARKS")
    print("=" * 70)
    
    # Test configurations: (B, M, N, K)
    configs = [
        # Small batch, varying M
        (4, 1, 1280, 8192),
        (4, 32, 1280, 8192),
        (4, 64, 1280, 8192),
        (4, 128, 1280, 8192),
        (4, 256, 1280, 8192),
        (4, 512, 1280, 8192),
        # Medium batch
        (8, 64, 256, 512),
        (8, 128, 512, 1024),
        (8, 256, 1024, 2048),
        # Larger batch
        (16, 128, 8192, 1024),
        (16, 256, 8192, 1024),
        (16, 512, 8192, 1024),
        # Square-ish
        (8, 1024, 1024, 1024),
        (4, 2048, 2048, 2048),
    ]
    
    results = []
    
    print(f"\n{'B':>4} {'M':>6} {'N':>6} {'K':>6} | {'Baseline':>10} {'Ultra':>10} | {'Speedup':>8}")
    print("-" * 70)
    
    dtype = torch.bfloat16
    
    for B, M, N, K in configs:
        torch.cuda.empty_cache()
        
        x, weight, x_scale, w_scale, bias = generate_batched_gemm_a8w8_inputs(B, M, N, K, dtype)
        
        try:
            # Benchmark baseline
            baseline_time = benchmark_kernel(
                batched_gemm_a8w8, x, weight, x_scale, w_scale, bias, dtype
            )
            
            # Benchmark ultra
            ultra_time = benchmark_kernel(
                ultra_batched_gemm_a8w8, x, weight, x_scale, w_scale, bias, dtype
            )
            
            speedup = baseline_time / ultra_time
            
            print(f"{B:>4} {M:>6} {N:>6} {K:>6} | {baseline_time:>9.3f}ms {ultra_time:>9.3f}ms | {speedup:>7.3f}x")
            
            results.append({
                'B': B,
                'M': M,
                'N': N,
                'K': K,
                'Baseline_ms': round(baseline_time, 3),
                'Ultra_ms': round(ultra_time, 3),
                'Speedup': round(speedup, 3),
            })
            
        except Exception as e:
            print(f"{B:>4} {M:>6} {N:>6} {K:>6} | ERROR: {e}")
    
    # Calculate average speedup
    if results:
        avg_speedup = sum(r['Speedup'] for r in results) / len(results)
        max_speedup = max(r['Speedup'] for r in results)
        min_speedup = min(r['Speedup'] for r in results)
        
        print("-" * 70)
        print(f"Average Speedup: {avg_speedup:.3f}x")
        print(f"Max Speedup: {max_speedup:.3f}x")
        print(f"Min Speedup: {min_speedup:.3f}x")
    
    return results


def save_results_to_csv(results, filename):
    """Save benchmark results to CSV file."""
    os.makedirs(os.path.dirname(filename), exist_ok=True)
    
    with open(filename, 'w', newline='') as f:
        if results:
            writer = csv.DictWriter(f, fieldnames=results[0].keys())
            writer.writeheader()
            writer.writerows(results)
    
    print(f"\nResults saved to: {filename}")


def main():
    print("=" * 70)
    print("ULTRA BATCHED GEMM A8W8 OPTIMIZATION TEST")
    print("=" * 70)
    print()
    
    # Run correctness tests
    correctness_passed = test_correctness()
    
    if not correctness_passed:
        print("Aborting benchmarks due to correctness failures.")
        return
    
    # Run benchmarks
    results = run_benchmarks()
    
    # Save to CSV
    csv_path = "/root/Kernel/aiter/benchmark_results/ultra_batched_gemm_a8w8_benchmark.csv"
    save_results_to_csv(results, csv_path)
    
    print("\n" + "=" * 70)
    print("TEST COMPLETE")
    print("=" * 70)


if __name__ == "__main__":
    main()


