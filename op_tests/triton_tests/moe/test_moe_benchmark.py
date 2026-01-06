# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.

"""
MoE Kernel Benchmark and Test Suite

This script tests and benchmarks the fused_moe kernel performance including:
- Latency measurements
- Memory usage tracking
- Correctness validation
"""

import torch
import time
import gc
from typing import Dict, Tuple, List
import triton

from aiter.ops.triton.moe_op import (
    fused_moe as triton_moe,
    moe_set_use_persistent_kernel as triton_moe_set_use_persistent_kernel,
)
from aiter.ops.triton.utils.moe_config_utils import get_optimal_moe_config_func
from aiter.ops.triton.utils.types import torch_to_triton_dtype


def torch_moe_ref(
    a: torch.Tensor,
    b: torch.Tensor,
    topk_ids: torch.Tensor,
    topk_weights: torch.Tensor,
    routed_weight: bool,
    dtype: torch.dtype,
) -> torch.Tensor:
    """Reference implementation using PyTorch"""
    M, K = a.shape
    E, N, _ = b.shape
    top_k = topk_ids.shape[1]
    
    # Repeat a -> (M, top_k, K)
    a_expanded = a.unsqueeze(1).repeat(1, top_k, 1)
    # (M, top_k, N, K)
    b_indexed = b[topk_ids]
    
    c = torch.einsum("mek,menk->men", a_expanded.to(dtype), b_indexed.to(dtype))
    
    if routed_weight:
        c *= topk_weights.unsqueeze(-1)
    
    return c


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


def prepare_inputs(
    M: int, N: int, K: int, top_k: int, E: int, routed_weight: bool, dtype: torch.dtype
) -> Dict:
    """Prepare inputs for MoE kernel"""
    a = torch.randn((M, K), dtype=dtype, device="cuda")
    b = torch.rand((E, N, K), dtype=dtype, device="cuda")
    c = torch.zeros((M, top_k, N), dtype=dtype, device="cuda")
    
    values = torch.randn(M, E, dtype=dtype, device="cuda")
    softmax_vals = torch.softmax(values, dim=1)
    topk_weights, topk_ids = torch.topk(softmax_vals, k=top_k, dim=1)
    
    moe_config_func = get_optimal_moe_config_func(dtype)
    config = moe_config_func(M)
    
    sorted_token_ids, expert_ids, num_tokens_post_padded = torch_moe_align_block_size_ref(
        topk_ids, config["BLOCK_SIZE_M"], E
    )
    
    return {
        "a": a,
        "b": b,
        "c": c,
        "topk_weights": topk_weights,
        "topk_ids": topk_ids,
        "sorted_token_ids": sorted_token_ids,
        "expert_ids": expert_ids,
        "num_tokens_post_padded": num_tokens_post_padded,
        "config": config,
        "routed_weight": routed_weight,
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
    inputs: Dict,
    persistent: bool = False,
    warmup_iters: int = 10,
    bench_iters: int = 100,
) -> Dict:
    """Benchmark the MoE kernel and return timing + memory stats"""
    
    triton_moe_set_use_persistent_kernel(persistent)
    
    # Reset memory stats
    torch.cuda.reset_peak_memory_stats()
    gc.collect()
    torch.cuda.empty_cache()
    
    # Get baseline memory
    mem_before = get_memory_stats()
    
    a = inputs["a"]
    b = inputs["b"]
    c = inputs["c"].clone()
    
    compute_type = torch_to_triton_dtype[inputs["dtype"]]
    
    # Warmup
    for _ in range(warmup_iters):
        c.zero_()
        triton_moe(
            a, b, c,
            None, None, None,  # A_scale, B_scale, B_zp
            inputs["topk_weights"],
            inputs["topk_ids"],
            inputs["sorted_token_ids"],
            inputs["expert_ids"],
            inputs["num_tokens_post_padded"],
            inputs["routed_weight"],
            inputs["top_k"],
            compute_type,
            use_fp8_w8a8=False,
            use_int8_w8a16=False,
            use_int4_w4a16=False,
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
        triton_moe(
            a, b, c,
            None, None, None,
            inputs["topk_weights"],
            inputs["topk_ids"],
            inputs["sorted_token_ids"],
            inputs["expert_ids"],
            inputs["num_tokens_post_padded"],
            inputs["routed_weight"],
            inputs["top_k"],
            compute_type,
            use_fp8_w8a8=False,
            use_int8_w8a16=False,
            use_int4_w4a16=False,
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
    tolerance: float = 1e-4,
) -> Dict:
    """Validate triton output against reference implementation"""
    
    ref_output = torch_moe_ref(
        inputs["a"],
        inputs["b"],
        inputs["topk_ids"],
        inputs["topk_weights"],
        inputs["routed_weight"],
        inputs["dtype"],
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


def run_benchmark_suite(dtype: torch.dtype = torch.bfloat16):
    """Run the complete benchmark suite"""
    
    print("=" * 80)
    print("MoE Kernel Benchmark Suite")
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
        (256, 14336, 4096, 2, 8),   # Large batch
    ]
    
    results = []
    
    for M, N, K, top_k, E in test_configs:
        print(f"\n{'='*60}")
        print(f"Config: M={M}, N={N}, K={K}, top_k={top_k}, E={E}")
        print(f"{'='*60}")
        
        torch.manual_seed(42)
        inputs = prepare_inputs(M, N, K, top_k, E, routed_weight=True, dtype=dtype)
        
        # Test non-persistent kernel
        print("\n[Non-Persistent Kernel]")
        bench_result_np = benchmark_kernel(inputs, persistent=False)
        correctness_np = validate_correctness(inputs, bench_result_np["output"], tolerance=1e-2)
        
        print(f"  Latency: {bench_result_np['mean_latency_ms']:.4f} ms (min: {bench_result_np['min_latency_ms']:.4f}, max: {bench_result_np['max_latency_ms']:.4f})")
        print(f"  Peak Memory: {bench_result_np['peak_memory_mb']:.2f} MB")
        print(f"  Correctness: {'PASS' if correctness_np['is_correct'] else 'FAIL'} (max_abs_diff: {correctness_np['max_abs_diff']:.6f})")
        
        # Test persistent kernel
        print("\n[Persistent Kernel]")
        bench_result_p = benchmark_kernel(inputs, persistent=True)
        correctness_p = validate_correctness(inputs, bench_result_p["output"], tolerance=1e-2)
        
        print(f"  Latency: {bench_result_p['mean_latency_ms']:.4f} ms (min: {bench_result_p['min_latency_ms']:.4f}, max: {bench_result_p['max_latency_ms']:.4f})")
        print(f"  Peak Memory: {bench_result_p['peak_memory_mb']:.2f} MB")
        print(f"  Correctness: {'PASS' if correctness_p['is_correct'] else 'FAIL'} (max_abs_diff: {correctness_p['max_abs_diff']:.6f})")
        
        results.append({
            "config": (M, N, K, top_k, E),
            "non_persistent": bench_result_np,
            "persistent": bench_result_p,
            "correctness_np": correctness_np,
            "correctness_p": correctness_p,
        })
        
        # Cleanup
        gc.collect()
        torch.cuda.empty_cache()
    
    # Summary
    print("\n" + "=" * 80)
    print("SUMMARY")
    print("=" * 80)
    print(f"{'Config':<30} {'Non-Pers (ms)':<15} {'Persistent (ms)':<15} {'Speedup':<10}")
    print("-" * 80)
    
    for r in results:
        cfg = r["config"]
        cfg_str = f"M={cfg[0]}, N={cfg[1]//1000}k, K={cfg[2]}"
        np_time = r["non_persistent"]["mean_latency_ms"]
        p_time = r["persistent"]["mean_latency_ms"]
        speedup = np_time / p_time if p_time > 0 else 0
        print(f"{cfg_str:<30} {np_time:<15.4f} {p_time:<15.4f} {speedup:<10.2f}x")
    
    return results


if __name__ == "__main__":
    results = run_benchmark_suite(dtype=torch.bfloat16)


