"""
Test & Benchmark Suite for GEMM A8W8 Kernels
=============================================

Compares:
1. Baseline (original): gemm_a8w8.py kernel
2. Ultra-optimized: ultra_gemm_a8w8.py kernel

Tests correctness and measures performance speedups.
"""

import torch
import time
from typing import Optional

# Import both versions
from aiter.ops.triton.gemm_a8w8 import gemm_a8w8 as baseline_gemm_a8w8
from aiter.ops.triton.ultra_gemm_a8w8 import ultra_gemm_a8w8

torch.manual_seed(42)


# ============================================================================
# Reference PyTorch implementation
# ============================================================================

def torch_gemm_a8w8_ref(
    x: torch.Tensor,
    w: torch.Tensor,
    x_scale: torch.Tensor,
    w_scale: torch.Tensor,
    bias: Optional[torch.Tensor] = None,
    dtype: torch.dtype = torch.bfloat16,
) -> torch.Tensor:
    """
    Reference PyTorch implementation of INT8 GEMM with scaling.
    """
    # Convert to float for accurate computation
    x_float = x.to(torch.float32)
    w_float = w.to(torch.float32)
    
    # Matrix multiply
    result = torch.matmul(x_float, w_float.T)
    
    # Apply scales
    x_scale_2d = x_scale.view(-1, 1) if x_scale.dim() == 1 else x_scale
    w_scale_2d = w_scale.view(1, -1) if w_scale.dim() == 1 else w_scale
    result = result * x_scale_2d * w_scale_2d
    
    # Add bias
    if bias is not None:
        result = result + bias
    
    return result.to(dtype)


# ============================================================================
# Test data generators
# ============================================================================

def generate_gemm_data(
    M: int,
    N: int,
    K: int,
    dtype_input: torch.dtype = torch.int8,
    dtype_output: torch.dtype = torch.bfloat16,
    device: str = "cuda",
    with_bias: bool = False,
):
    """Generate test data for GEMM A8W8."""
    # Create INT8 matrices
    x = torch.randint(-128, 127, (M, K), dtype=dtype_input, device=device)
    w = torch.randint(-128, 127, (N, K), dtype=dtype_input, device=device)
    
    # Create scales (typically small positive values)
    x_scale = torch.rand(M, dtype=torch.float32, device=device) * 0.1 + 0.01
    w_scale = torch.rand(N, dtype=torch.float32, device=device) * 0.1 + 0.01
    
    # Optional bias
    bias = None
    if with_bias:
        bias = torch.randn(N, dtype=dtype_output, device=device) * 0.1
    
    return x, w, x_scale, w_scale, bias


# ============================================================================
# Correctness tests
# ============================================================================

def test_correctness(M, N, K, with_bias=False, dtype=torch.bfloat16):
    """Test that ultra kernel produces same output as baseline."""
    print(f"\n[Testing M={M}, N={N}, K={K}, bias={with_bias}]")
    
    x, w, x_scale, w_scale, bias = generate_gemm_data(
        M, N, K, with_bias=with_bias, dtype_output=dtype
    )
    
    # Reference
    y_ref = torch_gemm_a8w8_ref(x, w, x_scale, w_scale, bias, dtype)
    
    # Baseline
    y_baseline = baseline_gemm_a8w8(x, w, x_scale, w_scale, bias, dtype)
    
    # Ultra-optimized
    y_ultra = ultra_gemm_a8w8(x, w, x_scale, w_scale, bias, dtype)
    
    # Compare baseline to reference
    try:
        torch.testing.assert_close(y_baseline, y_ref, atol=0.5, rtol=0.1)
        print("  ✓ Baseline matches reference")
    except AssertionError as e:
        print(f"  ✗ Baseline vs reference mismatch: {e}")
        return False
    
    # Compare ultra to baseline (should be identical)
    try:
        torch.testing.assert_close(y_ultra, y_baseline, atol=1e-3, rtol=1e-3)
        print("  ✓ Ultra matches baseline (exact)")
    except AssertionError as e:
        # Try with looser tolerance
        try:
            torch.testing.assert_close(y_ultra, y_baseline, atol=0.1, rtol=0.05)
            print("  ✓ Ultra matches baseline (within tolerance)")
        except AssertionError as e2:
            print(f"  ✗ Ultra vs baseline mismatch: {e2}")
            max_diff = (y_ultra - y_baseline).abs().max().item()
            print(f"    Max difference: {max_diff}")
            return False
    
    # Compare ultra to reference
    try:
        torch.testing.assert_close(y_ultra, y_ref, atol=0.5, rtol=0.1)
        print("  ✓ Ultra matches reference")
    except AssertionError as e:
        print(f"  ✗ Ultra vs reference mismatch: {e}")
        return False
    
    return True


def run_correctness_tests():
    """Run comprehensive correctness tests."""
    print("\n" + "=" * 60)
    print("CORRECTNESS TESTS")
    print("=" * 60)
    
    test_cases = [
        # (M, N, K, with_bias)
        (128, 128, 128, False),
        (256, 256, 256, False),
        (512, 512, 512, False),
        (1024, 1024, 1024, False),
        (128, 256, 512, False),
        (256, 512, 128, False),
        (1, 4096, 4096, False),      # Single row
        (4096, 1, 4096, False),      # Single column output
        (128, 128, 128, True),       # With bias
        (512, 512, 512, True),       # With bias
    ]
    
    all_passed = True
    for M, N, K, with_bias in test_cases:
        if not test_correctness(M, N, K, with_bias):
            all_passed = False
    
    return all_passed


# ============================================================================
# Benchmark utilities
# ============================================================================

def benchmark_kernel(fn, *args, warmup=10, iters=100, **kwargs) -> float:
    """Benchmark a kernel function and return average time in ms."""
    # Warmup
    for _ in range(warmup):
        fn(*args, **kwargs)
    torch.cuda.synchronize()
    
    # Benchmark
    start = time.perf_counter()
    for _ in range(iters):
        fn(*args, **kwargs)
    torch.cuda.synchronize()
    end = time.perf_counter()
    
    return (end - start) / iters * 1000  # Convert to ms


def compute_tflops(M, N, K, time_ms):
    """Compute TFLOPS for a GEMM operation."""
    # GEMM has 2*M*N*K FLOPs (multiply-add)
    flops = 2 * M * N * K
    tflops = flops / (time_ms / 1000) / 1e12
    return tflops


def run_benchmarks():
    """Run comprehensive benchmarks."""
    print("\n" + "=" * 80)
    print("GEMM A8W8 BENCHMARK SUITE")
    print("=" * 80)
    
    dtype = torch.bfloat16
    
    # Benchmark configurations
    configs = [
        # (M, N, K, description)
        (128, 4096, 4096, "Small M, large K/N"),
        (256, 4096, 4096, "Medium M"),
        (512, 4096, 4096, "Large M"),
        (1024, 4096, 4096, "Very large M"),
        (2048, 4096, 4096, "Huge M"),
        (4096, 4096, 4096, "Square large"),
        (1, 4096, 4096, "Single row"),
        (32, 4096, 4096, "Small batch"),
        (256, 7168, 7168, "DeepSeek-like dims"),
        (512, 7168, 7168, "DeepSeek-like dims x2"),
        (128, 14336, 4096, "MLP-like dims"),
        (256, 14336, 4096, "MLP-like dims x2"),
    ]
    
    print("\n" + "-" * 80)
    print(f"{'Config':<35} {'Baseline':<12} {'Ultra':<12} {'Speedup':<10} {'Base TFLOPS':<12} {'Ultra TFLOPS':<12}")
    print("-" * 80)
    
    results = []
    
    for M, N, K, desc in configs:
        x, w, x_scale, w_scale, bias = generate_gemm_data(M, N, K, dtype_output=dtype)
        
        # Benchmark baseline
        t_baseline = benchmark_kernel(
            baseline_gemm_a8w8,
            x, w, x_scale, w_scale, bias, dtype,
        )
        
        # Benchmark ultra
        t_ultra = benchmark_kernel(
            ultra_gemm_a8w8,
            x, w, x_scale, w_scale, bias, dtype,
        )
        
        speedup = t_baseline / t_ultra
        tflops_base = compute_tflops(M, N, K, t_baseline)
        tflops_ultra = compute_tflops(M, N, K, t_ultra)
        
        config_str = f"M={M}, N={N}, K={K}"
        print(f"{config_str:<35} {t_baseline:>10.3f}ms {t_ultra:>10.3f}ms "
              f"{speedup:>8.2f}x   {tflops_base:>10.2f}   {tflops_ultra:>10.2f}")
        
        results.append({
            'config': config_str,
            'desc': desc,
            'M': M, 'N': N, 'K': K,
            'baseline_ms': t_baseline,
            'ultra_ms': t_ultra,
            'speedup': speedup,
            'baseline_tflops': tflops_base,
            'ultra_tflops': tflops_ultra,
        })
    
    # Print summary
    print("\n" + "=" * 80)
    print("SUMMARY")
    print("=" * 80)
    
    avg_speedup = sum(r['speedup'] for r in results) / len(results)
    max_speedup = max(r['speedup'] for r in results)
    min_speedup = min(r['speedup'] for r in results)
    avg_tflops_base = sum(r['baseline_tflops'] for r in results) / len(results)
    avg_tflops_ultra = sum(r['ultra_tflops'] for r in results) / len(results)
    
    print(f"\nAverage speedup: {avg_speedup:.2f}x")
    print(f"Maximum speedup: {max_speedup:.2f}x")
    print(f"Minimum speedup: {min_speedup:.2f}x")
    print(f"\nAverage TFLOPS (Baseline): {avg_tflops_base:.2f}")
    print(f"Average TFLOPS (Ultra):    {avg_tflops_ultra:.2f}")
    
    return results


if __name__ == "__main__":
    print("=" * 80)
    print("GEMM A8W8 Test & Benchmark Suite")
    print("=" * 80)
    
    # Run correctness tests
    all_passed = run_correctness_tests()
    
    if all_passed:
        print("\n" + "=" * 60)
        print("ALL CORRECTNESS TESTS PASSED!")
        print("=" * 60)
    else:
        print("\n" + "=" * 60)
        print("SOME CORRECTNESS TESTS FAILED!")
        print("=" * 60)
    
    # Run benchmarks
    run_benchmarks()
    
    print("\n" + "=" * 80)
    print("Test suite completed!")
    print("=" * 80)



