# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
"""
Benchmark script for quant_moe.py quantization kernels.
Measures latency and memory usage for each kernel variant.
"""

import torch
import time
import gc
from typing import Callable, Tuple
from dataclasses import dataclass

from aiter.ops.triton.quant_moe import (
    downcast_to_static_fp8,
    downcast_to_static_fp8_3d,
    downcast_to_mxfp,
    upcast_from_mxfp,
    DequantScaleRoundingMode,
)


@dataclass
class BenchmarkResult:
    """Result of a single benchmark run."""
    name: str
    shape: str
    dtype_in: str
    dtype_out: str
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


def benchmark_downcast_static_fp8(
    M: int, N: int, dtype_in: torch.dtype
) -> BenchmarkResult:
    """Benchmark static FP8 downcast."""
    
    def setup():
        x = torch.randn((M, N), dtype=dtype_in, device="cuda")
        scale = torch.tensor([0.5], dtype=torch.float32, device="cuda")
        return (x, scale)
    
    def kernel(x, scale):
        return downcast_to_static_fp8(x, scale)
    
    avg, min_, max_, mem = benchmark_kernel(kernel, setup)
    
    # Calculate throughput
    bytes_per_element_in = 2  # bf16/fp16
    bytes_per_element_out = 1  # fp8
    total_bytes = M * N * (bytes_per_element_in + bytes_per_element_out)
    throughput = (total_bytes / (avg / 1e6)) / (1024 * 1024 * 1024)  # GB/s
    
    return BenchmarkResult(
        name="downcast_static_fp8",
        shape=f"{M}x{N}",
        dtype_in=str(dtype_in),
        dtype_out="fp8_e4m3fn",
        avg_latency_us=avg,
        min_latency_us=min_,
        max_latency_us=max_,
        memory_mb=mem,
        throughput_gb_s=throughput,
    )


def benchmark_downcast_static_fp8_3d(
    E: int, M: int, N: int, dtype_in: torch.dtype
) -> BenchmarkResult:
    """Benchmark 3D static FP8 downcast."""
    
    def setup():
        x = torch.randn((E, M, N), dtype=dtype_in, device="cuda")
        scale = torch.tensor([0.5], dtype=torch.float32, device="cuda")
        return (x, scale)
    
    def kernel(x, scale):
        return downcast_to_static_fp8_3d(x, scale)
    
    avg, min_, max_, mem = benchmark_kernel(kernel, setup)
    
    bytes_per_element_in = 2
    bytes_per_element_out = 1
    total_bytes = E * M * N * (bytes_per_element_in + bytes_per_element_out)
    throughput = (total_bytes / (avg / 1e6)) / (1024 * 1024 * 1024)
    
    return BenchmarkResult(
        name="downcast_static_fp8_3d",
        shape=f"{E}x{M}x{N}",
        dtype_in=str(dtype_in),
        dtype_out="fp8_e4m3fn",
        avg_latency_us=avg,
        min_latency_us=min_,
        max_latency_us=max_,
        memory_mb=mem,
        throughput_gb_s=throughput,
    )


def benchmark_downcast_mxfp(
    M: int, N: int, dtype_in: torch.dtype, out_quant_type: torch.dtype
) -> BenchmarkResult:
    """Benchmark MXFP downcast."""
    
    def setup():
        x = torch.randn((M, N), dtype=dtype_in, device="cuda")
        return (x,)
    
    def kernel(x):
        return downcast_to_mxfp(x, out_quant_type, axis=-1)
    
    avg, min_, max_, mem = benchmark_kernel(kernel, setup)
    
    bytes_per_element_in = 2
    if out_quant_type == torch.uint8:  # FP4 packed
        bytes_per_element_out = 0.5
    else:  # FP8
        bytes_per_element_out = 1
    total_bytes = M * N * (bytes_per_element_in + bytes_per_element_out)
    throughput = (total_bytes / (avg / 1e6)) / (1024 * 1024 * 1024)
    
    type_name = {
        torch.uint8: "mxfp4",
        torch.float8_e4m3fn: "mxfp8_e4m3",
        torch.float8_e5m2: "mxfp8_e5m2",
    }
    
    return BenchmarkResult(
        name="downcast_mxfp",
        shape=f"{M}x{N}",
        dtype_in=str(dtype_in),
        dtype_out=type_name.get(out_quant_type, str(out_quant_type)),
        avg_latency_us=avg,
        min_latency_us=min_,
        max_latency_us=max_,
        memory_mb=mem,
        throughput_gb_s=throughput,
    )


def benchmark_upcast_mxfp(
    M: int, N: int, quant_dtype: torch.dtype, out_dtype: torch.dtype
) -> BenchmarkResult:
    """Benchmark MXFP upcast."""
    
    def setup():
        x = torch.randn((M, N), dtype=out_dtype, device="cuda")
        quant_tensor, scale = downcast_to_mxfp(x, quant_dtype, axis=-1)
        return (quant_tensor, scale, out_dtype, -1)
    
    def kernel(quant_tensor, scale, dtype, axis):
        return upcast_from_mxfp(quant_tensor, scale, dtype, axis)
    
    avg, min_, max_, mem = benchmark_kernel(kernel, setup)
    
    if quant_dtype == torch.uint8:  # FP4 packed
        bytes_per_element_in = 0.5
    else:  # FP8
        bytes_per_element_in = 1
    bytes_per_element_out = 2
    total_bytes = M * N * (bytes_per_element_in + bytes_per_element_out)
    throughput = (total_bytes / (avg / 1e6)) / (1024 * 1024 * 1024)
    
    type_name = {
        torch.uint8: "mxfp4",
        torch.float8_e4m3fn: "mxfp8_e4m3",
        torch.float8_e5m2: "mxfp8_e5m2",
    }
    
    return BenchmarkResult(
        name="upcast_mxfp",
        shape=f"{M}x{N}",
        dtype_in=type_name.get(quant_dtype, str(quant_dtype)),
        dtype_out=str(out_dtype),
        avg_latency_us=avg,
        min_latency_us=min_,
        max_latency_us=max_,
        memory_mb=mem,
        throughput_gb_s=throughput,
    )


def print_results(results: list[BenchmarkResult]):
    """Print benchmark results in a table format."""
    print("\n" + "=" * 140)
    print(f"{'Kernel':<25} {'Shape':>15} {'dtype_in':>12} {'dtype_out':>15} "
          f"{'Avg(us)':>12} {'Min(us)':>12} {'Max(us)':>12} {'Mem(MB)':>10} {'GB/s':>10}")
    print("=" * 140)
    
    for r in results:
        print(f"{r.name:<25} {r.shape:>15} {r.dtype_in:>12} {r.dtype_out:>15} "
              f"{r.avg_latency_us:>12.2f} {r.min_latency_us:>12.2f} {r.max_latency_us:>12.2f} "
              f"{r.memory_mb:>10.2f} {r.throughput_gb_s:>10.2f}")
    
    print("=" * 140)


def run_benchmarks():
    """Run all benchmarks."""
    # Test configurations
    configs_2d = [
        (32, 64),
        (64, 128),
        (128, 256),
        (256, 512),
        (512, 1024),
        (1024, 2048),
        (2048, 4096),
        (4096, 8192),
        # DeepSeek-like shapes
        (128, 7168),
        (256, 14336),
        (512, 7168),
        (1024, 14336),
    ]
    
    configs_3d = [
        (8, 32, 64),
        (16, 64, 128),
        (32, 128, 256),
        (64, 256, 512),
    ]
    
    results = []
    
    print(f"\nRunning quant_moe benchmarks...")
    print(f"Device: {torch.cuda.get_device_name()}")
    
    # Benchmark downcast_to_static_fp8
    print("\n--- downcast_to_static_fp8 ---")
    for M, N in configs_2d:
        try:
            r = benchmark_downcast_static_fp8(M, N, torch.bfloat16)
            results.append(r)
            print(f"  {M}x{N}: {r.avg_latency_us:.2f} us, {r.throughput_gb_s:.2f} GB/s")
        except Exception as e:
            print(f"  {M}x{N}: FAILED - {e}")
    
    # Benchmark downcast_to_static_fp8_3d
    print("\n--- downcast_to_static_fp8_3d ---")
    for E, M, N in configs_3d:
        try:
            r = benchmark_downcast_static_fp8_3d(E, M, N, torch.bfloat16)
            results.append(r)
            print(f"  {E}x{M}x{N}: {r.avg_latency_us:.2f} us, {r.throughput_gb_s:.2f} GB/s")
        except Exception as e:
            print(f"  {E}x{M}x{N}: FAILED - {e}")
    
    # Benchmark downcast_to_mxfp (FP8)
    print("\n--- downcast_to_mxfp (FP8 e4m3) ---")
    for M, N in configs_2d:
        try:
            r = benchmark_downcast_mxfp(M, N, torch.bfloat16, torch.float8_e4m3fn)
            results.append(r)
            print(f"  {M}x{N}: {r.avg_latency_us:.2f} us, {r.throughput_gb_s:.2f} GB/s")
        except Exception as e:
            print(f"  {M}x{N}: FAILED - {e}")
    
    # Benchmark downcast_to_mxfp (FP4)
    print("\n--- downcast_to_mxfp (FP4) ---")
    for M, N in configs_2d:
        # FP4 requires N to be even for packing
        if N % 2 == 0:
            try:
                r = benchmark_downcast_mxfp(M, N, torch.bfloat16, torch.uint8)
                results.append(r)
                print(f"  {M}x{N}: {r.avg_latency_us:.2f} us, {r.throughput_gb_s:.2f} GB/s")
            except Exception as e:
                print(f"  {M}x{N}: FAILED - {e}")
    
    # Benchmark upcast_from_mxfp (FP8)
    print("\n--- upcast_from_mxfp (FP8 e4m3) ---")
    for M, N in configs_2d:
        try:
            r = benchmark_upcast_mxfp(M, N, torch.float8_e4m3fn, torch.bfloat16)
            results.append(r)
            print(f"  {M}x{N}: {r.avg_latency_us:.2f} us, {r.throughput_gb_s:.2f} GB/s")
        except Exception as e:
            print(f"  {M}x{N}: FAILED - {e}")
    
    # Benchmark upcast_from_mxfp (FP4)
    print("\n--- upcast_from_mxfp (FP4) ---")
    for M, N in configs_2d:
        if N % 2 == 0:
            try:
                r = benchmark_upcast_mxfp(M, N, torch.uint8, torch.bfloat16)
                results.append(r)
                print(f"  {M}x{N}: {r.avg_latency_us:.2f} us, {r.throughput_gb_s:.2f} GB/s")
            except Exception as e:
                print(f"  {M}x{N}: FAILED - {e}")
    
    print_results(results)
    return results


if __name__ == "__main__":
    run_benchmarks()


