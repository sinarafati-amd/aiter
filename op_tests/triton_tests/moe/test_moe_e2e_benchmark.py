# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.

"""
E2E MoE Kernel Benchmark and Performance Test Suite

This script benchmarks the e2e_moe kernel performance including:
- Latency measurements
- Memory usage tracking
- Correctness validation
"""

import torch
import gc
from typing import Dict, Tuple, List
import time

from aiter.ops.triton.moe_op_e2e import (
    e2e_moe as triton_e2e_moe,
    moe_set_use_persistent_kernel as triton_e2e_moe_set_use_persistent_kernel,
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

    # Repeat a -> (M, top_k, K)
    a_expanded = a.unsqueeze(1).repeat(1, top_k, 1)
    w1_indexed = w1[topk_ids]

    intermediate = torch.einsum(
        "mek,menk->men", a_expanded.to(dtype), w1_indexed.to(dtype)
    )

    # Apply SiLU and mul
    silu_out = torch_silu_and_mul_ref(intermediate.view(-1, N))
    silu_out = silu_out.view(M, top_k, N // 2)

    # Second matmul with W2
    w2_indexed = w2[topk_ids]
    c = torch.einsum("mek,menk->men", silu_out.to(dtype), w2_indexed.to(dtype))

    if routed_weight:
        c *= topk_weights.unsqueeze(-1)

    return c


def get_default_config_moe_e2e(persistent: bool) -> Dict[str, int]:
    if persistent:
        return {
            "BLOCK_SIZE_M": 64,
            "BLOCK_SIZE_N1": 128,
            "BLOCK_SIZE_N2": 64,
            "BLOCK_SIZE_K1": 64,
            "BLOCK_SIZE_K2": 64,
        }
    return {
        "BLOCK_SIZE_M": 64,
        "BLOCK_SIZE_N": 128,
        "BLOCK_SIZE_K1": 64,
        "BLOCK_SIZE_K2": 64,
        "GROUP_SIZE_M": 2,
    }


def prepare_e2e_inputs(
    M: int,
    N: int,
    K: int,
    top_k: int,
    E: int,
    dtype: torch.dtype,
    persistent: bool = False,
) -> Dict:
    """Prepare inputs for e2e_moe kernel benchmarking"""
    a = torch.randn((M, K), dtype=dtype, device="cuda")
    w1 = torch.rand((E, N, K), dtype=dtype, device="cuda")
    w2 = torch.rand((E, K, N // 2), dtype=dtype, device="cuda")
    c = torch.zeros((M, top_k, K), dtype=dtype, device="cuda")

    values = torch.randn(M, E, dtype=dtype, device="cuda")
    softmax_vals = torch.softmax(values, dim=1)
    topk_weights, topk_ids = torch.topk(softmax_vals, k=top_k, dim=1)

    config = get_default_config_moe_e2e(persistent)
    sorted_token_ids, expert_ids, num_tokens_post_padded = torch_moe_align_block_size_ref(
        topk_ids, config["BLOCK_SIZE_M"], E
    )

    intermediate = None
    if persistent:
        intermediate = torch.zeros((M * top_k, N // 2), dtype=torch.float32, device="cuda")

    return {
        "a": a,
        "w1": w1,
        "w2": w2,
        "c": c,
        "intermediate": intermediate,
        "topk_weights": topk_weights,
        "topk_ids": topk_ids,
        "sorted_token_ids": sorted_token_ids,
        "expert_ids": expert_ids,
        "num_tokens_post_padded": num_tokens_post_padded,
        "config": config,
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


def benchmark_e2e_kernel(
    inputs: Dict,
    persistent: bool = False,
    warmup_iters: int = 10,
    bench_iters: int = 100,
) -> Dict:
    """Benchmark the e2e_moe kernel and return timing + memory stats"""

    triton_e2e_moe_set_use_persistent_kernel(persistent)

    # Reset memory stats
    torch.cuda.reset_peak_memory_stats()
    gc.collect()
    torch.cuda.empty_cache()

    # Get baseline memory
    mem_before = get_memory_stats()

    a = inputs["a"]
    w1 = inputs["w1"]
    w2 = inputs["w2"]
    c = inputs["c"].clone()
    intermediate = inputs["intermediate"]

    # Warmup
    for _ in range(warmup_iters):
        c.zero_()
        triton_e2e_moe(
            a, w1, w2, intermediate, c,
            None, None, None,  # scales
            inputs["topk_weights"],
            inputs["sorted_token_ids"],
            inputs["topk_ids"],
            inputs["expert_ids"],
            inputs["num_tokens_post_padded"],
            mul_routed_weight=True,
            top_k=inputs["top_k"],
            use_fp8_w8a8=False,
            use_int8_w8a16=False,
            config=inputs["config"],
        )

    torch.cuda.synchronize()

    # Benchmark
    start_event = torch.cuda.Event(enable_timing=True)
    end_event = torch.cuda.Event(enable_timing=True)

    times = []
    for _ in range(bench_iters):
        c.zero_()
        start_event.record()
        triton_e2e_moe(
            a, w1, w2, intermediate, c,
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
            config=inputs["config"],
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
        "output": c.clone(),
    }


def validate_correctness(
    inputs: Dict,
    triton_output: torch.Tensor,
    tolerance: float = 1e-2,
) -> Dict:
    """Validate triton output against reference implementation"""

    ref_output = torch_e2e_moe_ref(
        inputs["a"],
        inputs["w1"],
        inputs["w2"],
        inputs["topk_ids"],
        inputs["topk_weights"],
        routed_weight=True,
        dtype=inputs["dtype"],
    )

    abs_diff = torch.abs(triton_output - ref_output)
    rel_diff = abs_diff / (torch.abs(ref_output) + 1e-8)

    max_abs_diff = abs_diff.max().item()
    max_rel_diff = rel_diff.max().item()
    mean_abs_diff = abs_diff.mean().item()

    is_correct = max_abs_diff < tolerance or max_rel_diff < tolerance

    return {
        "is_correct": is_correct,
        "max_abs_diff": max_abs_diff,
        "max_rel_diff": max_rel_diff,
        "mean_abs_diff": mean_abs_diff,
        "tolerance": tolerance,
    }


def run_benchmark_suite(dtype: torch.dtype = torch.bfloat16) -> List[Dict]:
    """Run the complete benchmark suite for e2e_moe kernel"""

    print("=" * 80)
    print("E2E MoE Kernel Benchmark Suite")
    print("=" * 80)
    print(f"Device: {torch.cuda.get_device_name(0)}")
    print(f"Data type: {dtype}")
    print()

    # Test configurations: (M, N, K, top_k, E)
    test_configs = [
        (1, 14336, 4096, 2, 8),     # Small batch
        (4, 14336, 4096, 2, 8),     # Small batch
        (16, 14336, 4096, 2, 8),    # Medium batch
        (32, 14336, 4096, 2, 8),    # Medium batch
        (64, 14336, 4096, 2, 8),    # Larger batch
        (128, 14336, 4096, 2, 8),   # Large batch
    ]

    results = []

    for M, N, K, top_k, E in test_configs:
        print(f"\n{'='*60}")
        print(f"Config: M={M}, N={N}, K={K}, top_k={top_k}, E={E}")
        print(f"{'='*60}")

        torch.manual_seed(42)
        inputs = prepare_e2e_inputs(M, N, K, top_k, E, dtype, persistent=False)

        # Test non-persistent kernel
        print("\n[Non-Persistent Kernel]")
        bench_result = benchmark_e2e_kernel(inputs, persistent=False)
        correctness = validate_correctness(inputs, bench_result["output"], tolerance=1e-2)

        print(f"  Latency: {bench_result['mean_latency_ms']:.4f} ms (min: {bench_result['min_latency_ms']:.4f}, max: {bench_result['max_latency_ms']:.4f})")
        print(f"  Peak Memory: {bench_result['peak_memory_mb']:.2f} MB")
        print(f"  Correctness: {'PASS' if correctness['is_correct'] else 'FAIL'} (max_abs_diff: {correctness['max_abs_diff']:.6f})")

        results.append({
            "config": (M, N, K, top_k, E),
            "benchmark": bench_result,
            "correctness": correctness,
        })

        # Cleanup
        gc.collect()
        torch.cuda.empty_cache()

    # Summary
    print("\n" + "=" * 80)
    print("SUMMARY")
    print("=" * 80)
    print(f"{'Config':<35} {'Latency (ms)':<15} {'Memory (MB)':<15} {'Correct':<10}")
    print("-" * 80)

    for r in results:
        cfg = r["config"]
        cfg_str = f"M={cfg[0]}, N={cfg[1]//1000}k, K={cfg[2]}, E={cfg[4]}"
        latency = r["benchmark"]["mean_latency_ms"]
        memory = r["benchmark"]["peak_memory_mb"]
        correct = "PASS" if r["correctness"]["is_correct"] else "FAIL"
        print(f"{cfg_str:<35} {latency:<15.4f} {memory:<15.2f} {correct:<10}")

    return results


if __name__ == "__main__":
    results = run_benchmark_suite(dtype=torch.bfloat16)


