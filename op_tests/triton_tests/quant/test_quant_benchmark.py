# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.

"""
Benchmark script for quantization kernels.
Measures latency and memory usage for each kernel variant.
"""

import torch
import time
import gc
from typing import Callable, Dict, Any, Tuple
from dataclasses import dataclass

from aiter.ops.triton.quant import (
    static_per_tensor_quant_fp8_i8,
    dynamic_per_tensor_quant_fp8_i8,
    dynamic_per_token_quant_fp8_i8,
    dynamic_mxfp4_quant,
)
from aiter.ops.triton.utils.types import get_fp8_e4m3_dtype


@dataclass
class BenchmarkResult:
    """Result of a single benchmark run."""
    name: str
    M: int
    N: int
    dtype_in: str
    dtype_quant: str
    avg_latency_us: float
    min_latency_us: float
    max_latency_us: float
    memory_mb: float
    throughput_gb_s: float


def get_memory_usage_mb() -> float:
    """Get current GPU memory usage in MB."""
    torch.cuda.synchronize()
    return torch.cuda.memory_allocated() / (1024 * 1024)


def benchmark_kernel(
    kernel_fn: Callable,
    setup_fn: Callable,
    warmup_iters: int = 10,
    benchmark_iters: int = 100,
) -> Tuple[float, float, float, float]:
    """
    Benchmark a kernel function.
    
    Returns:
        (avg_latency_us, min_latency_us, max_latency_us, memory_mb)
    """
    torch.cuda.synchronize()
    gc.collect()
    torch.cuda.empty_cache()
    
    # Setup data
    args = setup_fn()
    
    # Warmup
    for _ in range(warmup_iters):
        kernel_fn(*args)
    torch.cuda.synchronize()
    
    # Measure memory
    gc.collect()
    torch.cuda.empty_cache()
    torch.cuda.reset_peak_memory_stats()
    
    mem_before = get_memory_usage_mb()
    args = setup_fn()
    kernel_fn(*args)
    torch.cuda.synchronize()
    mem_after = torch.cuda.max_memory_allocated() / (1024 * 1024)
    memory_mb = mem_after - mem_before
    
    # Benchmark
    latencies = []
    for _ in range(benchmark_iters):
        args = setup_fn()
        
        start_event = torch.cuda.Event(enable_timing=True)
        end_event = torch.cuda.Event(enable_timing=True)
        
        start_event.record()
        kernel_fn(*args)
        end_event.record()
        
        torch.cuda.synchronize()
        latency_ms = start_event.elapsed_time(end_event)
        latencies.append(latency_ms * 1000)  # Convert to microseconds
    
    avg_latency = sum(latencies) / len(latencies)
    min_latency = min(latencies)
    max_latency = max(latencies)
    
    return avg_latency, min_latency, max_latency, memory_mb


def benchmark_static_per_tensor_quant(
    M: int, N: int, dtype_in: torch.dtype, dtype_quant: torch.dtype
) -> BenchmarkResult:
    """Benchmark static per tensor quantization."""
    
    def setup():
        x = torch.randn((M, N), dtype=dtype_in, device="cuda")
        scale = torch.randn(1, dtype=torch.float32, device="cuda").abs() + 0.01
        qx = torch.empty_like(x, dtype=dtype_quant, device="cuda")
        return (qx, x, scale)
    
    def kernel(qx, x, scale):
        return static_per_tensor_quant_fp8_i8(qx, x, scale)
    
    avg, min_, max_, mem = benchmark_kernel(kernel, setup)
    
    # Calculate throughput (read x + write qx)
    bytes_per_element_in = torch.finfo(dtype_in).bits // 8 if torch.is_floating_point(torch.zeros(1, dtype=dtype_in)) else 4
    bytes_per_element_out = 1  # fp8/int8
    total_bytes = M * N * (bytes_per_element_in + bytes_per_element_out)
    throughput = (total_bytes / (avg / 1e6)) / (1024 * 1024 * 1024)  # GB/s
    
    return BenchmarkResult(
        name="static_per_tensor_quant",
        M=M, N=N,
        dtype_in=str(dtype_in),
        dtype_quant=str(dtype_quant),
        avg_latency_us=avg,
        min_latency_us=min_,
        max_latency_us=max_,
        memory_mb=mem,
        throughput_gb_s=throughput,
    )


def benchmark_dynamic_per_tensor_quant(
    M: int, N: int, dtype_in: torch.dtype, dtype_quant: torch.dtype
) -> BenchmarkResult:
    """Benchmark dynamic per tensor quantization."""
    
    def setup():
        x = torch.randn((M, N), dtype=dtype_in, device="cuda")
        qx = torch.empty_like(x, dtype=dtype_quant, device="cuda")
        scale_out = torch.zeros(1, dtype=torch.float32, device="cuda")
        return (qx, x, scale_out)
    
    def kernel(qx, x, scale_out):
        return dynamic_per_tensor_quant_fp8_i8(qx, x, scale_out)
    
    avg, min_, max_, mem = benchmark_kernel(kernel, setup)
    
    bytes_per_element_in = torch.finfo(dtype_in).bits // 8 if torch.is_floating_point(torch.zeros(1, dtype=dtype_in)) else 4
    bytes_per_element_out = 1
    total_bytes = M * N * (bytes_per_element_in + bytes_per_element_out)
    throughput = (total_bytes / (avg / 1e6)) / (1024 * 1024 * 1024)
    
    return BenchmarkResult(
        name="dynamic_per_tensor_quant",
        M=M, N=N,
        dtype_in=str(dtype_in),
        dtype_quant=str(dtype_quant),
        avg_latency_us=avg,
        min_latency_us=min_,
        max_latency_us=max_,
        memory_mb=mem,
        throughput_gb_s=throughput,
    )


def benchmark_dynamic_per_token_quant(
    M: int, N: int, dtype_in: torch.dtype, dtype_quant: torch.dtype
) -> BenchmarkResult:
    """Benchmark dynamic per token quantization."""
    
    def setup():
        x = torch.randn((M, N), dtype=dtype_in, device="cuda")
        qx = torch.empty_like(x, dtype=dtype_quant, device="cuda")
        scale_out = torch.zeros(M, dtype=torch.float32, device="cuda")
        return (qx, x, scale_out)
    
    def kernel(qx, x, scale_out):
        return dynamic_per_token_quant_fp8_i8(qx, x, scale_out)
    
    avg, min_, max_, mem = benchmark_kernel(kernel, setup)
    
    bytes_per_element_in = torch.finfo(dtype_in).bits // 8 if torch.is_floating_point(torch.zeros(1, dtype=dtype_in)) else 4
    bytes_per_element_out = 1
    total_bytes = M * N * (bytes_per_element_in + bytes_per_element_out)
    throughput = (total_bytes / (avg / 1e6)) / (1024 * 1024 * 1024)
    
    return BenchmarkResult(
        name="dynamic_per_token_quant",
        M=M, N=N,
        dtype_in=str(dtype_in),
        dtype_quant=str(dtype_quant),
        avg_latency_us=avg,
        min_latency_us=min_,
        max_latency_us=max_,
        memory_mb=mem,
        throughput_gb_s=throughput,
    )


def benchmark_dynamic_mxfp4_quant(
    M: int, N: int, dtype_in: torch.dtype
) -> BenchmarkResult:
    """Benchmark dynamic MXFP4 quantization."""
    
    def setup():
        x = torch.randn((M, N), dtype=dtype_in, device="cuda")
        return (x,)
    
    def kernel(x):
        return dynamic_mxfp4_quant(x)
    
    avg, min_, max_, mem = benchmark_kernel(kernel, setup)
    
    bytes_per_element_in = 2  # bf16
    bytes_per_element_out = 0.5  # fp4
    total_bytes = M * N * (bytes_per_element_in + bytes_per_element_out)
    throughput = (total_bytes / (avg / 1e6)) / (1024 * 1024 * 1024)
    
    return BenchmarkResult(
        name="dynamic_mxfp4_quant",
        M=M, N=N,
        dtype_in=str(dtype_in),
        dtype_quant="mxfp4",
        avg_latency_us=avg,
        min_latency_us=min_,
        max_latency_us=max_,
        memory_mb=mem,
        throughput_gb_s=throughput,
    )


def print_results(results: list[BenchmarkResult]):
    """Print benchmark results in a table format."""
    print("\n" + "=" * 120)
    print(f"{'Kernel':<30} {'M':>8} {'N':>8} {'dtype_in':>12} {'dtype_quant':>12} "
          f"{'Avg(us)':>12} {'Min(us)':>12} {'Max(us)':>12} {'Mem(MB)':>10} {'GB/s':>10}")
    print("=" * 120)
    
    for r in results:
        print(f"{r.name:<30} {r.M:>8} {r.N:>8} {r.dtype_in:>12} {r.dtype_quant:>12} "
              f"{r.avg_latency_us:>12.2f} {r.min_latency_us:>12.2f} {r.max_latency_us:>12.2f} "
              f"{r.memory_mb:>10.2f} {r.throughput_gb_s:>10.2f}")
    
    print("=" * 120)


def run_benchmarks(use_optimized: bool = False):
    """Run all benchmarks."""
    from aiter.ops.triton.quant_optimized import (
        static_per_tensor_quant_fp8_i8_optimized,
        dynamic_per_tensor_quant_fp8_i8_optimized,
        dynamic_per_token_quant_fp8_i8_optimized,
        dynamic_mxfp4_quant_optimized,
    )
    
    # Test configurations (M, N) for different scenarios
    configs = [
        (32, 32),       # Small
        (128, 128),     # Medium
        (256, 256),     # Medium-Large
        (512, 512),     # Large
        (1024, 1024),   # Very Large
        (2048, 2048),   # Extra Large
        (4096, 4096),   # Huge
        # Non-square common shapes
        (1, 4096),      # Single token, large hidden dim
        (32, 4096),     # Batch tokens
        (128, 7168),    # Common hidden size (DeepSeek)
        (256, 14336),   # Common FFN size
    ]
    
    fp8_dtype = get_fp8_e4m3_dtype()
    results = []
    
    print(f"\nRunning benchmarks (optimized={use_optimized})...")
    print(f"Device: {torch.cuda.get_device_name()}")
    print(f"FP8 dtype: {fp8_dtype}")
    
    for M, N in configs:
        print(f"\n--- Config: M={M}, N={N} ---")
        
        # Static per tensor quant (fp8)
        try:
            r = benchmark_static_per_tensor_quant(M, N, torch.bfloat16, fp8_dtype)
            results.append(r)
            print(f"  static_per_tensor_quant: {r.avg_latency_us:.2f} us, {r.throughput_gb_s:.2f} GB/s")
        except Exception as e:
            print(f"  static_per_tensor_quant: FAILED - {e}")
        
        # Dynamic per tensor quant (fp8)
        try:
            r = benchmark_dynamic_per_tensor_quant(M, N, torch.bfloat16, fp8_dtype)
            results.append(r)
            print(f"  dynamic_per_tensor_quant: {r.avg_latency_us:.2f} us, {r.throughput_gb_s:.2f} GB/s")
        except Exception as e:
            print(f"  dynamic_per_tensor_quant: FAILED - {e}")
        
        # Dynamic per token quant (fp8)
        try:
            r = benchmark_dynamic_per_token_quant(M, N, torch.bfloat16, fp8_dtype)
            results.append(r)
            print(f"  dynamic_per_token_quant: {r.avg_latency_us:.2f} us, {r.throughput_gb_s:.2f} GB/s")
        except Exception as e:
            print(f"  dynamic_per_token_quant: FAILED - {e}")
        
        # Dynamic MXFP4 quant (only for N divisible by 2)
        if N >= 4 and (N // 2) % 2 == 0:
            try:
                r = benchmark_dynamic_mxfp4_quant(M, N, torch.bfloat16)
                results.append(r)
                print(f"  dynamic_mxfp4_quant: {r.avg_latency_us:.2f} us, {r.throughput_gb_s:.2f} GB/s")
            except Exception as e:
                print(f"  dynamic_mxfp4_quant: FAILED - {e}")
    
    print_results(results)
    return results


def run_comparison_benchmark():
    """Run comparison benchmark between original and optimized kernels."""
    from aiter.ops.triton.quant_optimized import (
        static_per_tensor_quant_fp8_i8_optimized,
        dynamic_per_tensor_quant_fp8_i8_optimized,
        dynamic_per_token_quant_fp8_i8_optimized,
        dynamic_mxfp4_quant_optimized,
    )
    
    configs = [
        (128, 128),
        (256, 256),
        (512, 512),
        (1024, 1024),
        (2048, 2048),
        (4096, 4096),
        (128, 7168),
        (256, 14336),
    ]
    
    fp8_dtype = get_fp8_e4m3_dtype()
    
    print("\n" + "=" * 100)
    print("QUANTIZATION KERNEL OPTIMIZATION COMPARISON REPORT")
    print("=" * 100)
    print(f"Device: {torch.cuda.get_device_name()}")
    print(f"FP8 dtype: {fp8_dtype}")
    print("=" * 100)
    
    results = []
    
    # Static per tensor quant comparison
    print("\n### Static Per-Tensor Quantization (FP8) ###")
    print(f"{'M':>8} {'N':>8} {'Original (us)':>15} {'Optimized (us)':>15} {'Speedup':>10}")
    print("-" * 60)
    
    for M, N in configs:
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=torch.bfloat16, device="cuda")
        scale = torch.randn(1, dtype=torch.float32, device="cuda").abs() + 0.01
        
        def run_orig():
            out = torch.empty_like(x, dtype=fp8_dtype)
            return static_per_tensor_quant_fp8_i8(out, x, scale)
        
        def run_opt():
            out = torch.empty_like(x, dtype=fp8_dtype)
            return static_per_tensor_quant_fp8_i8_optimized(out, x, scale)
        
        orig_avg, _, _, _ = benchmark_kernel(run_orig, lambda: ())
        opt_avg, _, _, _ = benchmark_kernel(run_opt, lambda: ())
        speedup = orig_avg / opt_avg
        
        print(f"{M:>8} {N:>8} {orig_avg:>15.2f} {opt_avg:>15.2f} {speedup:>9.2f}x")
        results.append(("static_per_tensor", M, N, orig_avg, opt_avg, speedup))
    
    # Dynamic per token quant comparison
    print("\n### Dynamic Per-Token Quantization (FP8) ###")
    print(f"{'M':>8} {'N':>8} {'Original (us)':>15} {'Optimized (us)':>15} {'Speedup':>10}")
    print("-" * 60)
    
    for M, N in configs:
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=torch.bfloat16, device="cuda")
        
        def run_orig():
            out = torch.empty_like(x, dtype=fp8_dtype)
            scale = torch.zeros(M, dtype=torch.float32, device="cuda")
            return dynamic_per_token_quant_fp8_i8(out, x, scale)
        
        def run_opt():
            out = torch.empty_like(x, dtype=fp8_dtype)
            scale = torch.zeros(M, dtype=torch.float32, device="cuda")
            return dynamic_per_token_quant_fp8_i8_optimized(out, x, scale)
        
        orig_avg, _, _, _ = benchmark_kernel(run_orig, lambda: ())
        opt_avg, _, _, _ = benchmark_kernel(run_opt, lambda: ())
        speedup = orig_avg / opt_avg
        
        print(f"{M:>8} {N:>8} {orig_avg:>15.2f} {opt_avg:>15.2f} {speedup:>9.2f}x")
        results.append(("dynamic_per_token", M, N, orig_avg, opt_avg, speedup))
    
    # Dynamic MXFP4 quant comparison
    print("\n### Dynamic MXFP4 Quantization ###")
    print(f"{'M':>8} {'N':>8} {'Original (us)':>15} {'Optimized (us)':>15} {'Speedup':>10}")
    print("-" * 60)
    
    mxfp4_configs = [(M, N) for M, N in configs if N >= 4 and (N // 2) % 2 == 0]
    for M, N in mxfp4_configs:
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=torch.bfloat16, device="cuda")
        
        orig_avg, _, _, _ = benchmark_kernel(dynamic_mxfp4_quant, lambda: (x,))
        opt_avg, _, _, _ = benchmark_kernel(dynamic_mxfp4_quant_optimized, lambda: (x,))
        speedup = orig_avg / opt_avg
        
        print(f"{M:>8} {N:>8} {orig_avg:>15.2f} {opt_avg:>15.2f} {speedup:>9.2f}x")
        results.append(("dynamic_mxfp4", M, N, orig_avg, opt_avg, speedup))
    
    # Summary
    print("\n" + "=" * 100)
    print("SUMMARY")
    print("=" * 100)
    
    static_speedups = [r[5] for r in results if r[0] == "static_per_tensor"]
    token_speedups = [r[5] for r in results if r[0] == "dynamic_per_token"]
    mxfp4_speedups = [r[5] for r in results if r[0] == "dynamic_mxfp4"]
    
    print(f"\nStatic Per-Tensor Quant:")
    print(f"  Average speedup: {sum(static_speedups)/len(static_speedups):.2f}x")
    print(f"  Max speedup: {max(static_speedups):.2f}x")
    print(f"  Min speedup: {min(static_speedups):.2f}x")
    
    print(f"\nDynamic Per-Token Quant:")
    print(f"  Average speedup: {sum(token_speedups)/len(token_speedups):.2f}x")
    print(f"  Max speedup: {max(token_speedups):.2f}x")
    print(f"  Min speedup: {min(token_speedups):.2f}x")
    
    print(f"\nDynamic MXFP4 Quant:")
    print(f"  Average speedup: {sum(mxfp4_speedups)/len(mxfp4_speedups):.2f}x")
    print(f"  Max speedup: {max(mxfp4_speedups):.2f}x")
    print(f"  Min speedup: {min(mxfp4_speedups):.2f}x")
    
    all_speedups = static_speedups + token_speedups + mxfp4_speedups
    print(f"\nOverall:")
    print(f"  Average speedup: {sum(all_speedups)/len(all_speedups):.2f}x")
    
    return results


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Benchmark quant kernels")
    parser.add_argument("--optimized", action="store_true", help="Use optimized kernels")
    parser.add_argument("--compare", action="store_true", help="Run comparison between original and optimized")
    args = parser.parse_args()
    
    if args.compare:
        run_comparison_benchmark()
    else:
        run_benchmarks(use_optimized=args.optimized)

