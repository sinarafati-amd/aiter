# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
"""
Comparison tests between original and optimized quant_moe kernels.
Verifies correctness and measures performance improvement.
"""

import torch
import pytest
import time
import gc
from typing import Callable, Tuple
from dataclasses import dataclass

# Original implementations
from aiter.ops.triton.quant_moe import (
    downcast_to_static_fp8,
    downcast_to_static_fp8_3d,
    downcast_to_mxfp,
    upcast_from_mxfp,
    DequantScaleRoundingMode,
)

# Optimized implementations
from aiter.ops.triton.quant_moe_optimized import (
    downcast_to_static_fp8_optimized,
    downcast_to_static_fp8_3d_optimized,
    downcast_to_mxfp_optimized,
    upcast_from_mxfp_optimized,
    DequantScaleRoundingMode as DequantScaleRoundingModeOpt,
)


ERROR_TOLERANCE = 1e-2  # As specified by user


@dataclass
class ComparisonResult:
    """Result of comparing original vs optimized kernel."""
    kernel_name: str
    shape: str
    original_latency_us: float
    optimized_latency_us: float
    speedup: float
    max_error: float
    mean_error: float
    passed: bool


def benchmark_kernel(
    kernel_fn: Callable,
    setup_fn: Callable,
    warmup_iters: int = 10,
    benchmark_iters: int = 100,
) -> float:
    """Benchmark kernel and return average latency in microseconds."""
    torch.cuda.synchronize()
    gc.collect()
    torch.cuda.empty_cache()
    
    args = setup_fn()
    
    # Warmup
    for _ in range(warmup_iters):
        kernel_fn(*args)
    torch.cuda.synchronize()
    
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
        latencies.append(latency_ms * 1000)
    
    return sum(latencies) / len(latencies)


class TestDowncastStaticFP8Comparison:
    """Compare original and optimized downcast_to_static_fp8."""
    
    @pytest.mark.parametrize("M, N", [
        (32, 64),
        (64, 128),
        (128, 256),
        (256, 512),
        (512, 1024),
        (1024, 2048),
        (2048, 4096),
        (4096, 8192),
        (128, 7168),
        (256, 14336),
    ])
    @pytest.mark.parametrize("dtype", [torch.bfloat16, torch.float16])
    def test_correctness(self, M: int, N: int, dtype):
        """Verify optimized kernel produces same results within tolerance."""
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=dtype, device="cuda")
        scale = torch.tensor([0.5], dtype=torch.float32, device="cuda")
        
        # Run original
        result_orig = downcast_to_static_fp8(x, scale)
        
        # Run optimized
        result_opt = downcast_to_static_fp8_optimized(x, scale)
        
        # Compare
        diff = torch.abs(result_orig.to(torch.float32) - result_opt.to(torch.float32))
        max_error = diff.max().item()
        mean_error = diff.mean().item()
        
        assert max_error <= ERROR_TOLERANCE, \
            f"Max error {max_error} exceeds tolerance {ERROR_TOLERANCE}"
        assert mean_error <= ERROR_TOLERANCE, \
            f"Mean error {mean_error} exceeds tolerance {ERROR_TOLERANCE}"


class TestDowncastStaticFP83DComparison:
    """Compare original and optimized downcast_to_static_fp8_3d."""
    
    @pytest.mark.parametrize("E, M, N", [
        (8, 32, 64),
        (16, 64, 128),
        (32, 128, 256),
        (64, 256, 512),
    ])
    @pytest.mark.parametrize("dtype", [torch.bfloat16])
    def test_correctness(self, E: int, M: int, N: int, dtype):
        """Verify optimized kernel produces same results within tolerance."""
        torch.manual_seed(42)
        x = torch.randn((E, M, N), dtype=dtype, device="cuda")
        scale = torch.tensor([0.25], dtype=torch.float32, device="cuda")
        
        result_orig = downcast_to_static_fp8_3d(x, scale)
        result_opt = downcast_to_static_fp8_3d_optimized(x, scale)
        
        diff = torch.abs(result_orig.to(torch.float32) - result_opt.to(torch.float32))
        max_error = diff.max().item()
        
        assert max_error <= ERROR_TOLERANCE, \
            f"Max error {max_error} exceeds tolerance {ERROR_TOLERANCE}"


class TestDowncastMXFPComparison:
    """Compare original and optimized downcast_to_mxfp."""
    
    @pytest.mark.parametrize("M, N", [
        (32, 64),
        (64, 128),
        (128, 256),
        (256, 512),
        (512, 1024),
        (1024, 2048),
    ])
    @pytest.mark.parametrize("quant_dtype", [torch.float8_e4m3fn, torch.float8_e5m2])
    def test_correctness_fp8(self, M: int, N: int, quant_dtype):
        """Verify optimized MXFP8 kernel produces same results."""
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=torch.bfloat16, device="cuda")
        
        quant_orig, scale_orig = downcast_to_mxfp(x, quant_dtype, axis=-1)
        quant_opt, scale_opt = downcast_to_mxfp_optimized(x, quant_dtype, axis=-1)
        
        # Compare scales
        scale_diff = (scale_orig.to(torch.int32) - scale_opt.to(torch.int32)).abs()
        assert scale_diff.max().item() == 0, "Scale tensors don't match"
        
        # Compare quantized values
        quant_diff = torch.abs(quant_orig.to(torch.float32) - quant_opt.to(torch.float32))
        max_error = quant_diff.max().item()
        
        assert max_error <= ERROR_TOLERANCE, \
            f"Max error {max_error} exceeds tolerance {ERROR_TOLERANCE}"
    
    @pytest.mark.parametrize("M, N", [
        (32, 64),
        (64, 128),
        (128, 256),
    ])
    def test_correctness_fp4(self, M: int, N: int):
        """Verify optimized MXFP4 kernel produces same results."""
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=torch.bfloat16, device="cuda")
        
        quant_orig, scale_orig = downcast_to_mxfp(x, torch.uint8, axis=-1)
        quant_opt, scale_opt = downcast_to_mxfp_optimized(x, torch.uint8, axis=-1)
        
        # Compare scales
        scale_diff = (scale_orig.to(torch.int32) - scale_opt.to(torch.int32)).abs()
        assert scale_diff.max().item() == 0, "Scale tensors don't match"
        
        # Compare packed values
        assert torch.equal(quant_orig, quant_opt), "Quantized tensors don't match"


class TestUpcastMXFPComparison:
    """Compare original and optimized upcast_from_mxfp."""
    
    @pytest.mark.parametrize("M, N", [
        (32, 64),
        (64, 128),
        (128, 256),
        (256, 512),
        (512, 1024),
    ])
    @pytest.mark.parametrize("quant_dtype", [torch.float8_e4m3fn])
    @pytest.mark.parametrize("out_dtype", [torch.bfloat16, torch.float16])
    def test_correctness_fp8(self, M: int, N: int, quant_dtype, out_dtype):
        """Verify optimized MXFP8 upcast produces same results."""
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=out_dtype, device="cuda") * 0.1
        
        # Quantize first (use original to ensure same input)
        quant_tensor, scale = downcast_to_mxfp(x, quant_dtype, axis=-1)
        
        # Upcast with both versions
        result_orig = upcast_from_mxfp(quant_tensor, scale, out_dtype, axis=-1)
        result_opt = upcast_from_mxfp_optimized(quant_tensor, scale, out_dtype, axis=-1)
        
        diff = torch.abs(result_orig.to(torch.float32) - result_opt.to(torch.float32))
        max_error = diff.max().item()
        
        assert max_error <= ERROR_TOLERANCE, \
            f"Max error {max_error} exceeds tolerance {ERROR_TOLERANCE}"
    
    @pytest.mark.parametrize("M, N", [
        (32, 64),
        (64, 128),
        (128, 256),
    ])
    def test_correctness_fp4(self, M: int, N: int):
        """Verify optimized MXFP4 upcast produces same results."""
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=torch.bfloat16, device="cuda") * 0.5
        
        quant_tensor, scale = downcast_to_mxfp(x, torch.uint8, axis=-1)
        
        result_orig = upcast_from_mxfp(quant_tensor, scale, torch.bfloat16, axis=-1)
        result_opt = upcast_from_mxfp_optimized(quant_tensor, scale, torch.bfloat16, axis=-1)
        
        diff = torch.abs(result_orig.to(torch.float32) - result_opt.to(torch.float32))
        max_error = diff.max().item()
        
        assert max_error <= ERROR_TOLERANCE, \
            f"Max error {max_error} exceeds tolerance {ERROR_TOLERANCE}"


def run_comparison_benchmark():
    """Run complete comparison benchmark and generate report."""
    configs = [
        (32, 64),
        (64, 128),
        (128, 256),
        (256, 512),
        (512, 1024),
        (1024, 2048),
        (2048, 4096),
        (4096, 8192),
        (128, 7168),
        (256, 14336),
        (512, 7168),
        (1024, 14336),
    ]
    
    results = []
    
    print("\n" + "=" * 100)
    print("QUANT_MOE KERNEL OPTIMIZATION COMPARISON REPORT")
    print("=" * 100)
    print(f"Device: {torch.cuda.get_device_name()}")
    print(f"Error tolerance: {ERROR_TOLERANCE}")
    print("=" * 100)
    
    # Test downcast_to_static_fp8
    print("\n### downcast_to_static_fp8 ###")
    print(f"{'M':>8} {'N':>8} {'Original (us)':>15} {'Optimized (us)':>15} {'Speedup':>10} {'Max Err':>10}")
    print("-" * 70)
    
    for M, N in configs:
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=torch.bfloat16, device="cuda")
        scale = torch.tensor([0.5], dtype=torch.float32, device="cuda")
        
        def setup():
            return (torch.randn((M, N), dtype=torch.bfloat16, device="cuda"),
                    torch.tensor([0.5], dtype=torch.float32, device="cuda"))
        
        orig_latency = benchmark_kernel(
            lambda x, s: downcast_to_static_fp8(x, s), setup
        )
        opt_latency = benchmark_kernel(
            lambda x, s: downcast_to_static_fp8_optimized(x, s), setup
        )
        
        # Check correctness
        result_orig = downcast_to_static_fp8(x, scale)
        result_opt = downcast_to_static_fp8_optimized(x, scale)
        diff = torch.abs(result_orig.to(torch.float32) - result_opt.to(torch.float32))
        max_error = diff.max().item()
        
        speedup = orig_latency / opt_latency
        passed = max_error <= ERROR_TOLERANCE
        
        results.append(ComparisonResult(
            kernel_name="downcast_static_fp8",
            shape=f"{M}x{N}",
            original_latency_us=orig_latency,
            optimized_latency_us=opt_latency,
            speedup=speedup,
            max_error=max_error,
            mean_error=diff.mean().item(),
            passed=passed,
        ))
        
        status = "✓" if passed else "✗"
        print(f"{M:>8} {N:>8} {orig_latency:>15.2f} {opt_latency:>15.2f} {speedup:>9.2f}x {max_error:>10.4f} {status}")
    
    # Test downcast_to_mxfp (FP8)
    print("\n### downcast_to_mxfp (FP8 e4m3) ###")
    print(f"{'M':>8} {'N':>8} {'Original (us)':>15} {'Optimized (us)':>15} {'Speedup':>10} {'Max Err':>10}")
    print("-" * 70)
    
    for M, N in configs:
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=torch.bfloat16, device="cuda")
        
        def setup():
            return (torch.randn((M, N), dtype=torch.bfloat16, device="cuda"),)
        
        orig_latency = benchmark_kernel(
            lambda x: downcast_to_mxfp(x, torch.float8_e4m3fn, axis=-1), setup
        )
        opt_latency = benchmark_kernel(
            lambda x: downcast_to_mxfp_optimized(x, torch.float8_e4m3fn, axis=-1), setup
        )
        
        quant_orig, _ = downcast_to_mxfp(x, torch.float8_e4m3fn, axis=-1)
        quant_opt, _ = downcast_to_mxfp_optimized(x, torch.float8_e4m3fn, axis=-1)
        diff = torch.abs(quant_orig.to(torch.float32) - quant_opt.to(torch.float32))
        max_error = diff.max().item()
        
        speedup = orig_latency / opt_latency
        passed = max_error <= ERROR_TOLERANCE
        
        results.append(ComparisonResult(
            kernel_name="downcast_mxfp_fp8",
            shape=f"{M}x{N}",
            original_latency_us=orig_latency,
            optimized_latency_us=opt_latency,
            speedup=speedup,
            max_error=max_error,
            mean_error=diff.mean().item(),
            passed=passed,
        ))
        
        status = "✓" if passed else "✗"
        print(f"{M:>8} {N:>8} {orig_latency:>15.2f} {opt_latency:>15.2f} {speedup:>9.2f}x {max_error:>10.4f} {status}")
    
    # Test upcast_from_mxfp (FP8)
    print("\n### upcast_from_mxfp (FP8 e4m3) ###")
    print(f"{'M':>8} {'N':>8} {'Original (us)':>15} {'Optimized (us)':>15} {'Speedup':>10} {'Max Err':>10}")
    print("-" * 70)
    
    for M, N in configs:
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=torch.bfloat16, device="cuda") * 0.1
        quant_tensor, scale = downcast_to_mxfp(x, torch.float8_e4m3fn, axis=-1)
        
        def setup():
            return (quant_tensor.clone(), scale.clone())
        
        orig_latency = benchmark_kernel(
            lambda q, s: upcast_from_mxfp(q, s, torch.bfloat16, axis=-1), setup
        )
        opt_latency = benchmark_kernel(
            lambda q, s: upcast_from_mxfp_optimized(q, s, torch.bfloat16, axis=-1), setup
        )
        
        result_orig = upcast_from_mxfp(quant_tensor, scale, torch.bfloat16, axis=-1)
        result_opt = upcast_from_mxfp_optimized(quant_tensor, scale, torch.bfloat16, axis=-1)
        diff = torch.abs(result_orig.to(torch.float32) - result_opt.to(torch.float32))
        max_error = diff.max().item()
        
        speedup = orig_latency / opt_latency
        passed = max_error <= ERROR_TOLERANCE
        
        results.append(ComparisonResult(
            kernel_name="upcast_mxfp_fp8",
            shape=f"{M}x{N}",
            original_latency_us=orig_latency,
            optimized_latency_us=opt_latency,
            speedup=speedup,
            max_error=max_error,
            mean_error=diff.mean().item(),
            passed=passed,
        ))
        
        status = "✓" if passed else "✗"
        print(f"{M:>8} {N:>8} {orig_latency:>15.2f} {opt_latency:>15.2f} {speedup:>9.2f}x {max_error:>10.4f} {status}")
    
    # Summary
    print("\n" + "=" * 100)
    print("SUMMARY")
    print("=" * 100)
    
    static_fp8_results = [r for r in results if r.kernel_name == "downcast_static_fp8"]
    mxfp_results = [r for r in results if r.kernel_name == "downcast_mxfp_fp8"]
    upcast_results = [r for r in results if r.kernel_name == "upcast_mxfp_fp8"]
    
    def print_summary(name, res_list):
        speedups = [r.speedup for r in res_list]
        passed = sum(1 for r in res_list if r.passed)
        total = len(res_list)
        
        if speedups:
            print(f"\n{name}:")
            print(f"  Correctness: {passed}/{total} tests passed")
            print(f"  Average speedup: {sum(speedups)/len(speedups):.2f}x")
            print(f"  Max speedup: {max(speedups):.2f}x")
            print(f"  Min speedup: {min(speedups):.2f}x")
    
    print_summary("downcast_to_static_fp8", static_fp8_results)
    print_summary("downcast_to_mxfp (FP8)", mxfp_results)
    print_summary("upcast_from_mxfp (FP8)", upcast_results)
    
    all_speedups = [r.speedup for r in results]
    all_passed = sum(1 for r in results if r.passed)
    
    print(f"\n{'='*50}")
    print(f"OVERALL:")
    print(f"  Total tests: {len(results)}")
    print(f"  Passed: {all_passed}/{len(results)}")
    print(f"  Average speedup: {sum(all_speedups)/len(all_speedups):.2f}x")
    print("=" * 100)
    
    return results


if __name__ == "__main__":
    run_comparison_benchmark()


