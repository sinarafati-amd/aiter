# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.

"""
E2E MoE Kernel Optimization Comparison Test

This script:
1. Tests both original and optimized e2e_moe kernels
2. Validates correctness (output matching within 1e-2 tolerance)
3. Measures latency and memory usage
4. Reports speedup achieved by optimization
"""

import torch
import gc
import pytest
from typing import Dict, Tuple, List
import time

from aiter.ops.triton.moe_op_e2e import (
    e2e_moe as original_e2e_moe,
    moe_set_use_persistent_kernel as original_set_persistent,
)
from aiter.ops.triton.moe_op_e2e_optimized import (
    e2e_moe_optimized,
    get_optimized_e2e_config,
)
from aiter.ops.triton.utils.moe_common import torch_silu_and_mul_ref


def _moe_align_block_size(
    topk_ids: torch.Tensor,
    num_experts: int,
    top_k: int,
    block_size: int,
    sorted_token_ids: torch.Tensor,
    expert_ids: torch.Tensor,
    num_tokens_post_pad: torch.Tensor,
) -> None:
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
        reordered_token_ids, dtype=sorted_token_ids.dtype, device=sorted_token_ids.device
    )
    expert_ids[:expert_length] = torch.tensor(
        reordered_expert_ids, dtype=expert_ids.dtype, device=expert_ids.device
    )

    if token_length < sorted_token_ids.numel():
        sorted_token_ids[token_length:] = topk_ids.numel()
    if expert_length < expert_ids.numel():
        expert_ids[expert_length:] = topk_ids.numel()

    num_tokens_post_pad.fill_(token_length)


def torch_moe_align_block_size_ref(
    topk_ids: torch.Tensor, block_size: int, num_experts: int
) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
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


def torch_e2e_moe_ref(
    a: torch.Tensor,
    w1: torch.Tensor,
    w2: torch.Tensor,
    topk_ids: torch.Tensor,
    topk_weights: torch.Tensor,
    routed_weight: bool,
    dtype: torch.dtype,
) -> torch.Tensor:
    """Reference implementation for e2e_moe using PyTorch"""
    M, K = a.shape
    E, N, _ = w1.shape
    top_k = topk_ids.shape[1]

    a_expanded = a.unsqueeze(1).repeat(1, top_k, 1)
    w1_indexed = w1[topk_ids]

    intermediate = torch.einsum(
        "mek,menk->men", a_expanded.to(dtype), w1_indexed.to(dtype)
    )

    silu_out = torch_silu_and_mul_ref(intermediate.view(-1, N))
    silu_out = silu_out.view(M, top_k, N // 2)

    w2_indexed = w2[topk_ids]
    c = torch.einsum("mek,menk->men", silu_out.to(dtype), w2_indexed.to(dtype))

    if routed_weight:
        c *= topk_weights.unsqueeze(-1)

    return c


def get_original_config() -> Dict[str, int]:
    return {
        "BLOCK_SIZE_M": 64,
        "BLOCK_SIZE_N": 128,
        "BLOCK_SIZE_K1": 64,
        "BLOCK_SIZE_K2": 64,
        "GROUP_SIZE_M": 2,
    }


def prepare_inputs(
    M: int,
    N: int,
    K: int,
    top_k: int,
    E: int,
    dtype: torch.dtype,
    block_size_m: int = 64,
) -> Dict:
    """Prepare inputs for kernel testing"""
    a = torch.randn((M, K), dtype=dtype, device="cuda")
    w1 = torch.rand((E, N, K), dtype=dtype, device="cuda")
    w2 = torch.rand((E, K, N // 2), dtype=dtype, device="cuda")
    c_original = torch.zeros((M, top_k, K), dtype=dtype, device="cuda")
    c_optimized = torch.zeros((M, top_k, K), dtype=dtype, device="cuda")

    values = torch.randn(M, E, dtype=dtype, device="cuda")
    softmax_vals = torch.softmax(values, dim=1)
    topk_weights, topk_ids = torch.topk(softmax_vals, k=top_k, dim=1)

    sorted_token_ids, expert_ids, num_tokens_post_padded = torch_moe_align_block_size_ref(
        topk_ids, block_size_m, E
    )

    return {
        "a": a,
        "w1": w1,
        "w2": w2,
        "c_original": c_original,
        "c_optimized": c_optimized,
        "topk_weights": topk_weights,
        "topk_ids": topk_ids,
        "sorted_token_ids": sorted_token_ids,
        "expert_ids": expert_ids,
        "num_tokens_post_padded": num_tokens_post_padded,
        "top_k": top_k,
        "dtype": dtype,
    }


def get_memory_stats() -> Dict:
    """Get current GPU memory statistics"""
    torch.cuda.synchronize()
    return {
        "allocated_mb": torch.cuda.memory_allocated() / 1024 / 1024,
        "reserved_mb": torch.cuda.memory_reserved() / 1024 / 1024,
        "max_allocated_mb": torch.cuda.max_memory_allocated() / 1024 / 1024,
    }


def benchmark_kernel(
    kernel_fn,
    inputs: Dict,
    config: Dict,
    warmup_iters: int = 10,
    bench_iters: int = 100,
    is_optimized: bool = False,
) -> Dict:
    """Benchmark a kernel and return timing + memory stats"""
    
    torch.cuda.reset_peak_memory_stats()
    gc.collect()
    torch.cuda.empty_cache()

    mem_before = get_memory_stats()

    a = inputs["a"]
    w1 = inputs["w1"]
    w2 = inputs["w2"]
    c = inputs["c_optimized"].clone() if is_optimized else inputs["c_original"].clone()

    # Warmup
    for _ in range(warmup_iters):
        c.zero_()
        kernel_fn(
            a, w1, w2, None, c,
            None, None, None,
            inputs["topk_weights"],
            inputs["sorted_token_ids"],
            inputs["topk_ids"],
            inputs["expert_ids"],
            inputs["num_tokens_post_padded"],
            mul_routed_weight=True,
            top_k=inputs["top_k"],
            use_fp8_w8a8=False,
            use_int8_w8a16=False,
            config=config,
        )

    torch.cuda.synchronize()

    # Benchmark
    start_event = torch.cuda.Event(enable_timing=True)
    end_event = torch.cuda.Event(enable_timing=True)

    times = []
    for _ in range(bench_iters):
        c.zero_()
        start_event.record()
        result = kernel_fn(
            a, w1, w2, None, c,
            None, None, None,
            inputs["topk_weights"],
            inputs["sorted_token_ids"],
            inputs["topk_ids"],
            inputs["expert_ids"],
            inputs["num_tokens_post_padded"],
            mul_routed_weight=True,
            top_k=inputs["top_k"],
            use_fp8_w8a8=False,
            use_int8_w8a16=False,
            config=config,
        )
        end_event.record()
        torch.cuda.synchronize()
        times.append(start_event.elapsed_time(end_event))

    mem_after = get_memory_stats()

    return {
        "mean_latency_ms": sum(times) / len(times),
        "min_latency_ms": min(times),
        "max_latency_ms": max(times),
        "std_latency_ms": (sum((t - sum(times)/len(times))**2 for t in times) / len(times)) ** 0.5,
        "memory_allocated_mb": mem_after["allocated_mb"] - mem_before["allocated_mb"],
        "peak_memory_mb": mem_after["max_allocated_mb"],
        "output": result.clone() if result is not None else c.clone(),
    }


def validate_outputs(
    original_output: torch.Tensor,
    optimized_output: torch.Tensor,
    ref_output: torch.Tensor,
    tolerance: float = 1e-2,
) -> Dict:
    """Validate both outputs against reference and each other"""

    # Original vs Reference
    orig_abs_diff = torch.abs(original_output - ref_output)
    orig_max_abs_diff = orig_abs_diff.max().item()
    orig_mean_abs_diff = orig_abs_diff.mean().item()

    # Optimized vs Reference
    opt_abs_diff = torch.abs(optimized_output - ref_output)
    opt_max_abs_diff = opt_abs_diff.max().item()
    opt_mean_abs_diff = opt_abs_diff.mean().item()

    # Original vs Optimized (direct comparison)
    direct_abs_diff = torch.abs(original_output - optimized_output)
    direct_max_abs_diff = direct_abs_diff.max().item()
    direct_mean_abs_diff = direct_abs_diff.mean().item()

    orig_correct = orig_max_abs_diff < tolerance
    opt_correct = opt_max_abs_diff < tolerance
    outputs_match = direct_max_abs_diff < tolerance

    return {
        "original_vs_ref_max_diff": orig_max_abs_diff,
        "original_vs_ref_mean_diff": orig_mean_abs_diff,
        "original_correct": orig_correct,
        "optimized_vs_ref_max_diff": opt_max_abs_diff,
        "optimized_vs_ref_mean_diff": opt_mean_abs_diff,
        "optimized_correct": opt_correct,
        "original_vs_optimized_max_diff": direct_max_abs_diff,
        "original_vs_optimized_mean_diff": direct_mean_abs_diff,
        "outputs_match": outputs_match,
        "tolerance": tolerance,
    }


# Pytest-based tests
@pytest.mark.parametrize(
    "M, N, K, top_k, E",
    [
        (16, 14336, 4096, 2, 8),
        (32, 14336, 4096, 2, 8),
        (64, 14336, 4096, 2, 8),
    ],
)
@pytest.mark.parametrize("dtype", [torch.bfloat16])
def test_e2e_moe_optimized_correctness(
    M: int, N: int, K: int, top_k: int, E: int, dtype: torch.dtype
):
    """Test that optimized kernel produces correct results"""
    torch.cuda.empty_cache()
    torch.manual_seed(42)

    original_set_persistent(False)
    original_config = get_original_config()
    optimized_config = get_optimized_e2e_config(M, N, K)

    inputs = prepare_inputs(M, N, K, top_k, E, dtype)

    # Run original kernel
    orig_out = original_e2e_moe(
        inputs["a"], inputs["w1"], inputs["w2"], None,
        inputs["c_original"].clone(),
        None, None, None,
        inputs["topk_weights"],
        inputs["sorted_token_ids"],
        inputs["topk_ids"],
        inputs["expert_ids"],
        inputs["num_tokens_post_padded"],
        mul_routed_weight=True,
        top_k=top_k,
        use_fp8_w8a8=False,
        use_int8_w8a16=False,
        config=original_config,
    )

    # Run optimized kernel
    opt_out = e2e_moe_optimized(
        inputs["a"], inputs["w1"], inputs["w2"], None,
        inputs["c_optimized"].clone(),
        None, None, None,
        inputs["topk_weights"],
        inputs["sorted_token_ids"],
        inputs["topk_ids"],
        inputs["expert_ids"],
        inputs["num_tokens_post_padded"],
        mul_routed_weight=True,
        top_k=top_k,
        use_fp8_w8a8=False,
        use_int8_w8a16=False,
        config=optimized_config,
    )

    # Reference output
    ref_out = torch_e2e_moe_ref(
        inputs["a"], inputs["w1"], inputs["w2"],
        inputs["topk_ids"], inputs["topk_weights"],
        routed_weight=True, dtype=dtype,
    )

    # Validate
    validation = validate_outputs(orig_out, opt_out, ref_out, tolerance=1e-2)
    
    assert validation["optimized_correct"], (
        f"Optimized output differs from reference: max_diff={validation['optimized_vs_ref_max_diff']}"
    )


def run_comparison_benchmark(dtype: torch.dtype = torch.bfloat16) -> List[Dict]:
    """Run full comparison benchmark between original and optimized kernels"""

    print("=" * 90)
    print("E2E MoE Kernel Optimization Comparison")
    print("=" * 90)
    print(f"Device: {torch.cuda.get_device_name(0)}")
    print(f"Data type: {dtype}")
    print()

    # Test configurations: (M, N, K, top_k, E)
    test_configs = [
        (1, 14336, 4096, 2, 8),
        (4, 14336, 4096, 2, 8),
        (16, 14336, 4096, 2, 8),
        (32, 14336, 4096, 2, 8),
        (64, 14336, 4096, 2, 8),
        (128, 14336, 4096, 2, 8),
    ]

    results = []

    original_set_persistent(False)

    for M, N, K, top_k, E in test_configs:
        print(f"\n{'='*70}")
        print(f"Config: M={M}, N={N}, K={K}, top_k={top_k}, E={E}")
        print(f"{'='*70}")

        torch.manual_seed(42)
        original_config = get_original_config()
        optimized_config = get_optimized_e2e_config(M, N, K)

        inputs = prepare_inputs(M, N, K, top_k, E, dtype)

        # Benchmark original kernel
        print("\n[Original Kernel]")
        print(f"  Config: {original_config}")
        orig_bench = benchmark_kernel(
            original_e2e_moe, inputs, original_config, is_optimized=False
        )
        print(f"  Latency: {orig_bench['mean_latency_ms']:.4f} ms (std: {orig_bench['std_latency_ms']:.4f})")
        print(f"  Peak Memory: {orig_bench['peak_memory_mb']:.2f} MB")

        # Benchmark optimized kernel
        print("\n[Optimized Kernel]")
        print(f"  Config: {optimized_config}")
        opt_bench = benchmark_kernel(
            e2e_moe_optimized, inputs, optimized_config, is_optimized=True
        )
        print(f"  Latency: {opt_bench['mean_latency_ms']:.4f} ms (std: {opt_bench['std_latency_ms']:.4f})")
        print(f"  Peak Memory: {opt_bench['peak_memory_mb']:.2f} MB")

        # Compute reference for validation
        ref_out = torch_e2e_moe_ref(
            inputs["a"], inputs["w1"], inputs["w2"],
            inputs["topk_ids"], inputs["topk_weights"],
            routed_weight=True, dtype=dtype,
        )

        # Validate outputs
        validation = validate_outputs(
            orig_bench["output"], opt_bench["output"], ref_out, tolerance=1e-2
        )

        # Compute speedup
        speedup = orig_bench["mean_latency_ms"] / opt_bench["mean_latency_ms"] if opt_bench["mean_latency_ms"] > 0 else 0

        print(f"\n[Comparison]")
        print(f"  Speedup: {speedup:.2f}x")
        print(f"  Original correct: {'PASS' if validation['original_correct'] else 'FAIL'} (max_diff: {validation['original_vs_ref_max_diff']:.6f})")
        print(f"  Optimized correct: {'PASS' if validation['optimized_correct'] else 'FAIL'} (max_diff: {validation['optimized_vs_ref_max_diff']:.6f})")
        print(f"  Outputs match: {'YES' if validation['outputs_match'] else 'NO'} (max_diff: {validation['original_vs_optimized_max_diff']:.6f})")

        results.append({
            "config": (M, N, K, top_k, E),
            "original_bench": orig_bench,
            "optimized_bench": opt_bench,
            "validation": validation,
            "speedup": speedup,
        })

        gc.collect()
        torch.cuda.empty_cache()

    # Summary table
    print("\n" + "=" * 90)
    print("SUMMARY")
    print("=" * 90)
    print(f"{'Config':<30} {'Original (ms)':<15} {'Optimized (ms)':<15} {'Speedup':<10} {'Correct':<10}")
    print("-" * 90)

    for r in results:
        cfg = r["config"]
        cfg_str = f"M={cfg[0]}, N={cfg[1]//1000}k, K={cfg[2]}"
        orig_time = r["original_bench"]["mean_latency_ms"]
        opt_time = r["optimized_bench"]["mean_latency_ms"]
        speedup = r["speedup"]
        correct = "PASS" if r["validation"]["optimized_correct"] else "FAIL"
        print(f"{cfg_str:<30} {orig_time:<15.4f} {opt_time:<15.4f} {speedup:<10.2f}x {correct:<10}")

    # Overall stats
    avg_speedup = sum(r["speedup"] for r in results) / len(results)
    all_correct = all(r["validation"]["optimized_correct"] for r in results)
    
    print("-" * 90)
    print(f"Average Speedup: {avg_speedup:.2f}x")
    print(f"All Tests Passed: {'YES' if all_correct else 'NO'}")

    return results


if __name__ == "__main__":
    results = run_comparison_benchmark(dtype=torch.bfloat16)


