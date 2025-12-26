# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
#
# Test and Benchmark Script for Ultra-Optimized MoE Kernel

import os
import sys
import time
import csv
import torch
import triton
import triton.language as tl

# Add aiter to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', '..'))

# Import baseline kernels
from aiter.ops.triton._triton_kernels.moe_op import (
    _fused_moe_kernel as baseline_kernel,
    _fused_moe_persistent_kernel as baseline_persistent_kernel,
)

# Import ultra optimized kernels
from aiter.ops.triton._triton_kernels.ultra_moe_op import (
    _ultra_fused_moe_kernel as ultra_kernel,
    _ultra_fused_moe_persistent_kernel as ultra_persistent_kernel,
)

from aiter.ops.triton.utils.device_info import get_num_xcds


def _moe_align_block_size(
    topk_ids: torch.Tensor,
    num_experts: int,
    top_k: int,
    block_size: int,
    sorted_token_ids: torch.Tensor,
    expert_ids: torch.Tensor,
    num_tokens_post_pad: torch.Tensor,
) -> None:
    """Helper to align block sizes for MoE."""
    M, top_k = topk_ids.shape

    expert_to_tokens = [[] for _ in range(num_experts)]
    for token_id in range(M):
        for j in range(top_k):
            e_id = topk_ids[token_id, j].item()
            expert_to_tokens[e_id].append(token_id * top_k + j)

    reordered_token_ids = []
    reordered_expert_ids = []

    for e_id in range(num_experts):
        tokens_for_expert = expert_to_tokens[e_id]
        num_tokens = len(tokens_for_expert)

        n_blocks = (num_tokens + block_size - 1) // block_size
        padded_size = n_blocks * block_size

        reordered_token_ids.extend(tokens_for_expert)
        reordered_expert_ids.extend([e_id] * n_blocks)

        if padded_size > num_tokens:
            pad_count = padded_size - num_tokens
            reordered_token_ids.extend([topk_ids.numel()] * pad_count)

    token_length = len(reordered_token_ids)
    expert_length = len(reordered_expert_ids)

    sorted_token_ids[:token_length] = torch.tensor(
        reordered_token_ids,
        dtype=sorted_token_ids.dtype,
        device=sorted_token_ids.device,
    )
    expert_ids[:expert_length] = torch.tensor(
        reordered_expert_ids, dtype=expert_ids.dtype, device=expert_ids.device
    )

    if token_length < sorted_token_ids.numel():
        sorted_token_ids[token_length:] = topk_ids.numel()
    if expert_length < expert_ids.numel():
        expert_ids[expert_length:] = topk_ids.numel()

    num_tokens_post_pad.fill_(token_length)


def moe_align_block_size_ref(
    topk_ids: torch.Tensor, block_size: int, num_experts: int
):
    """Reference implementation for block size alignment."""
    top_k = topk_ids.shape[1]
    sorted_ids = torch.empty(
        (topk_ids.numel() + num_experts * (block_size - 1),),
        dtype=torch.int32,
        device=topk_ids.device,
    )
    expert_ids = torch.empty(
        (topk_ids.numel() + num_experts,), dtype=torch.int32, device=topk_ids.device
    )
    sorted_ids.fill_(topk_ids.numel())
    num_tokens_post_pad = torch.empty((1), dtype=torch.int32, device=topk_ids.device)
    _moe_align_block_size(
        topk_ids,
        num_experts,
        top_k,
        block_size,
        sorted_ids,
        expert_ids,
        num_tokens_post_pad,
    )
    return sorted_ids, expert_ids, num_tokens_post_pad


def create_test_inputs(M, N, K, top_k, E, dtype=torch.bfloat16, device="cuda"):
    """Create test inputs for MoE kernel."""
    torch.manual_seed(42)
    
    a = torch.randn((M, K), dtype=dtype, device=device)
    b = torch.randn((E, N, K), dtype=dtype, device=device)
    c = torch.zeros((M, top_k, N), dtype=dtype, device=device)
    
    # Create routing
    values = torch.randn(M, E, dtype=dtype, device=device)
    softmax_vals = torch.softmax(values, dim=1)
    topk_weights, topk_ids = torch.topk(softmax_vals, k=top_k, dim=1)
    
    # Block size config
    config = {
        "BLOCK_SIZE_M": 64,
        "BLOCK_SIZE_N": 64,
        "BLOCK_SIZE_K": 32,
        "GROUP_SIZE_M": 8,
    }
    
    sorted_token_ids, expert_ids, num_tokens_post_padded = moe_align_block_size_ref(
        topk_ids, config["BLOCK_SIZE_M"], E
    )
    
    return (a, b, c, topk_weights, topk_ids, sorted_token_ids, 
            expert_ids, num_tokens_post_padded, config)


def run_baseline_kernel(a, b, c, topk_weights, topk_ids, sorted_token_ids, expert_ids,
                       num_tokens_post_padded, config, top_k, mul_routed_weight=False):
    """Run baseline MoE kernel."""
    M, K = a.shape
    E, N, _ = b.shape
    
    c_out = c.clone()
    
    # num_valid_tokens is M * top_k (the total number of token-expert pairs)
    num_valid_tokens = topk_ids.numel()
    
    num_pid_m = triton.cdiv(num_tokens_post_padded.item(), config["BLOCK_SIZE_M"])
    num_pid_n = triton.cdiv(N, config["BLOCK_SIZE_N"])
    grid_size = num_pid_m * num_pid_n
    
    baseline_kernel[(grid_size,)](
        a, b, c_out,
        None,  # a_scale
        None,  # b_scale
        topk_weights,
        sorted_token_ids,
        expert_ids,
        num_tokens_post_padded,
        N, K,
        num_valid_tokens,
        a.stride(0), a.stride(1),
        b.stride(0), b.stride(2), b.stride(1),
        c_out.stride(1), c_out.stride(2),
        0, 0,  # stride_asm, stride_ask
        0, 0, 0,  # stride_bse, stride_bsk, stride_bsn
        0, 0,  # group_n, group_k
        MUL_ROUTED_WEIGHT=mul_routed_weight,
        top_k=top_k,
        compute_type=tl.bfloat16,
        use_fp8_w8a8=False,
        use_int8_w8a16=False,
        NUM_XCDS=get_num_xcds(),
        **config,
    )
    
    return c_out


def run_ultra_kernel(a, b, c, topk_weights, topk_ids, sorted_token_ids, expert_ids,
                    num_tokens_post_padded, config, top_k, mul_routed_weight=False):
    """Run ultra-optimized MoE kernel."""
    M, K = a.shape
    E, N, _ = b.shape
    
    c_out = c.clone()
    
    # num_valid_tokens is M * top_k (the total number of token-expert pairs)
    num_valid_tokens = topk_ids.numel()
    
    num_pid_m = triton.cdiv(num_tokens_post_padded.item(), config["BLOCK_SIZE_M"])
    num_pid_n = triton.cdiv(N, config["BLOCK_SIZE_N"])
    grid_size = num_pid_m * num_pid_n
    
    ultra_kernel[(grid_size,)](
        a, b, c_out,
        None,  # a_scale
        None,  # b_scale
        topk_weights,
        sorted_token_ids,
        expert_ids,
        num_tokens_post_padded,
        N, K,
        num_valid_tokens,
        a.stride(0), a.stride(1),
        b.stride(0), b.stride(2), b.stride(1),
        c_out.stride(1), c_out.stride(2),
        0, 0,  # stride_asm, stride_ask
        0, 0, 0,  # stride_bse, stride_bsk, stride_bsn
        0, 0,  # group_n, group_k
        MUL_ROUTED_WEIGHT=mul_routed_weight,
        top_k=top_k,
        compute_type=tl.bfloat16,
        use_fp8_w8a8=False,
        use_int8_w8a16=False,
        NUM_XCDS=get_num_xcds(),
        **config,
    )
    
    return c_out


def test_correctness():
    """Test correctness of ultra kernel vs baseline."""
    print("=" * 60)
    print("CORRECTNESS TESTS")
    print("=" * 60)
    
    test_cases = [
        # M, N, K, top_k, E
        (16, 256, 128, 2, 4),
        (64, 512, 256, 2, 8),
        (128, 1024, 512, 4, 8),
        (256, 2048, 1024, 2, 8),
    ]
    
    all_passed = True
    
    for M, N, K, top_k, E in test_cases:
        print(f"\nTest: M={M}, N={N}, K={K}, top_k={top_k}, E={E}")
        
        (a, b, c, topk_weights, topk_ids, sorted_token_ids, 
         expert_ids, num_tokens_post_padded, config) = create_test_inputs(M, N, K, top_k, E)
        
        # Run both kernels
        baseline_out = run_baseline_kernel(
            a, b, c, topk_weights, topk_ids, sorted_token_ids, expert_ids,
            num_tokens_post_padded, config, top_k
        )
        
        ultra_out = run_ultra_kernel(
            a, b, c, topk_weights, topk_ids, sorted_token_ids, expert_ids,
            num_tokens_post_padded, config, top_k
        )
        
        # Compare outputs
        try:
            torch.testing.assert_close(ultra_out, baseline_out, rtol=1e-2, atol=1e-2)
            print(f"  ✓ PASSED")
        except AssertionError as e:
            print(f"  ✗ FAILED")
            max_diff = (ultra_out - baseline_out).abs().max().item()
            print(f"    Max diff: {max_diff}")
            all_passed = False
    
    print("\n" + "=" * 60)
    if all_passed:
        print("All correctness tests PASSED!")
    else:
        print("Some correctness tests FAILED!")
    print("=" * 60)
    
    return all_passed


def benchmark_kernels():
    """Benchmark baseline vs ultra kernels."""
    print("\n" + "=" * 60)
    print("PERFORMANCE BENCHMARKS")
    print("=" * 60)
    
    benchmark_configs = [
        # M, N, K, top_k, E
        (16, 1024, 512, 2, 8),
        (64, 2048, 1024, 2, 8),
        (128, 4096, 2048, 4, 8),
        (256, 4096, 2048, 2, 8),
        (512, 4096, 2048, 2, 8),
        (1024, 4096, 4096, 2, 8),
    ]
    
    warmup_iters = 5
    benchmark_iters = 20
    
    results = []
    
    for M, N, K, top_k, E in benchmark_configs:
        print(f"\nBenchmarking: M={M}, N={N}, K={K}, top_k={top_k}, E={E}")
        
        (a, b, c, topk_weights, topk_ids, sorted_token_ids, 
         expert_ids, num_tokens_post_padded, config) = create_test_inputs(M, N, K, top_k, E)
        
        # Warmup baseline
        for _ in range(warmup_iters):
            run_baseline_kernel(
                a, b, c, topk_weights, topk_ids, sorted_token_ids, expert_ids,
                num_tokens_post_padded, config, top_k
            )
        torch.cuda.synchronize()
        
        # Benchmark baseline
        start = time.perf_counter()
        for _ in range(benchmark_iters):
            run_baseline_kernel(
                a, b, c, topk_weights, topk_ids, sorted_token_ids, expert_ids,
                num_tokens_post_padded, config, top_k
            )
        torch.cuda.synchronize()
        baseline_time = (time.perf_counter() - start) / benchmark_iters * 1000
        
        # Warmup ultra
        for _ in range(warmup_iters):
            run_ultra_kernel(
                a, b, c, topk_weights, topk_ids, sorted_token_ids, expert_ids,
                num_tokens_post_padded, config, top_k
            )
        torch.cuda.synchronize()
        
        # Benchmark ultra
        start = time.perf_counter()
        for _ in range(benchmark_iters):
            run_ultra_kernel(
                a, b, c, topk_weights, topk_ids, sorted_token_ids, expert_ids,
                num_tokens_post_padded, config, top_k
            )
        torch.cuda.synchronize()
        ultra_time = (time.perf_counter() - start) / benchmark_iters * 1000
        
        speedup = baseline_time / ultra_time
        
        print(f"  Baseline: {baseline_time:.4f} ms")
        print(f"  Ultra:    {ultra_time:.4f} ms")
        print(f"  Speedup:  {speedup:.3f}x")
        
        results.append({
            "M": M,
            "N": N,
            "K": K,
            "top_k": top_k,
            "E": E,
            "baseline_ms": baseline_time,
            "ultra_ms": ultra_time,
            "speedup": speedup,
        })
    
    # Print summary table
    print("\n" + "=" * 80)
    print("SUMMARY TABLE")
    print("=" * 80)
    print(f"{'M':>6} {'N':>6} {'K':>6} {'top_k':>6} {'E':>4} {'Baseline(ms)':>12} {'Ultra(ms)':>12} {'Speedup':>10}")
    print("-" * 80)
    
    total_speedup = 0
    for r in results:
        print(f"{r['M']:>6} {r['N']:>6} {r['K']:>6} {r['top_k']:>6} {r['E']:>4} "
              f"{r['baseline_ms']:>12.4f} {r['ultra_ms']:>12.4f} {r['speedup']:>10.3f}x")
        total_speedup += r["speedup"]
    
    avg_speedup = total_speedup / len(results)
    max_speedup = max(r["speedup"] for r in results)
    min_speedup = min(r["speedup"] for r in results)
    
    print("-" * 80)
    print(f"Average Speedup: {avg_speedup:.3f}x")
    print(f"Max Speedup:     {max_speedup:.3f}x")
    print(f"Min Speedup:     {min_speedup:.3f}x")
    print("=" * 80)
    
    return results


def save_results_csv(results, filename):
    """Save benchmark results to CSV."""
    os.makedirs(os.path.dirname(filename), exist_ok=True)
    
    with open(filename, 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=[
            "M", "N", "K", "top_k", "E", "baseline_ms", "ultra_ms", "speedup"
        ])
        writer.writeheader()
        writer.writerows(results)
    
    print(f"\nResults saved to: {filename}")


def main():
    print("Ultra-Optimized MoE Kernel Test and Benchmark")
    print("=" * 60)
    
    # Run correctness tests
    correctness_passed = test_correctness()
    
    if not correctness_passed:
        print("\nSkipping benchmarks due to correctness failures.")
        return
    
    # Run benchmarks
    results = benchmark_kernels()
    
    # Save results
    csv_path = os.path.join(
        os.path.dirname(__file__), 
        "..", "..", "benchmark_results",
        "ultra_moe_op_benchmark.csv"
    )
    save_results_csv(results, csv_path)


if __name__ == "__main__":
    main()

