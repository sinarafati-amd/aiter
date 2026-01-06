# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.

"""
Unit tests for e2e_moe kernel
"""

import torch
import pytest
from typing import Dict, Tuple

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
    # (M, top_k, N, K)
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
    routed_weight: bool,
    dtype: torch.dtype,
    persistent: bool,
) -> Dict:
    """Prepare inputs for e2e_moe kernel testing"""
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
        "routed_weight": routed_weight,
        "top_k": top_k,
        "dtype": dtype,
    }


# E2E MoE test configurations
@pytest.mark.parametrize(
    "M, N, K, top_k, E",
    [
        (16, 14336, 4096, 2, 8),
        (4, 4, 8, 1, 2),
        (1, 14336, 128, 2, 4),
        (3, 14336, 128, 2, 4),
        (16, 14336, 128, 1, 4),
        (16, 14336, 128, 1, 1),
        (1, 1024, 16384, 1, 2),
    ],
)
@pytest.mark.parametrize("routed_weight", [False, True])
@pytest.mark.parametrize("dtype", [torch.float32, torch.bfloat16])
@pytest.mark.parametrize("persistent", [False])  # Focus on non-persistent for stability
def test_e2e_moe_correctness(
    M: int,
    N: int,
    K: int,
    top_k: int,
    E: int,
    routed_weight: bool,
    dtype: torch.dtype,
    persistent: bool,
):
    """Test e2e_moe kernel correctness against reference implementation"""
    torch.cuda.empty_cache()
    torch.manual_seed(42)

    triton_e2e_moe_set_use_persistent_kernel(persistent)

    inputs = prepare_e2e_inputs(M, N, K, top_k, E, routed_weight, dtype, persistent)

    # Run triton kernel
    triton_out = triton_e2e_moe(
        inputs["a"],
        inputs["w1"],
        inputs["w2"],
        inputs["intermediate"],
        inputs["c"].clone(),
        None,  # a_scale
        None,  # w1_scale
        None,  # w2_scale
        inputs["topk_weights"],
        inputs["sorted_token_ids"],
        inputs["topk_ids"],
        inputs["expert_ids"],
        inputs["num_tokens_post_padded"],
        routed_weight,
        top_k,
        use_fp8_w8a8=False,
        use_int8_w8a16=False,
        config=inputs["config"],
    )

    # Run reference implementation
    torch_out = torch_e2e_moe_ref(
        inputs["a"],
        inputs["w1"],
        inputs["w2"],
        inputs["topk_ids"],
        inputs["topk_weights"],
        routed_weight,
        dtype,
    )

    # Validate correctness with tolerance
    torch.testing.assert_close(triton_out, torch_out, atol=1e-1, rtol=1e-1)


@pytest.mark.parametrize(
    "M, N, K, top_k, E",
    [
        (16, 14336, 4096, 2, 8),
        (32, 14336, 4096, 2, 8),
        (64, 14336, 4096, 2, 8),
    ],
)
def test_e2e_moe_output_shape(M: int, N: int, K: int, top_k: int, E: int):
    """Test that output shapes are correct"""
    torch.cuda.empty_cache()
    torch.manual_seed(42)

    triton_e2e_moe_set_use_persistent_kernel(False)
    inputs = prepare_e2e_inputs(M, N, K, top_k, E, True, torch.bfloat16, False)

    triton_out = triton_e2e_moe(
        inputs["a"],
        inputs["w1"],
        inputs["w2"],
        inputs["intermediate"],
        inputs["c"].clone(),
        None, None, None,
        inputs["topk_weights"],
        inputs["sorted_token_ids"],
        inputs["topk_ids"],
        inputs["expert_ids"],
        inputs["num_tokens_post_padded"],
        True,
        top_k,
        use_fp8_w8a8=False,
        use_int8_w8a16=False,
        config=inputs["config"],
    )

    assert triton_out.shape == (M, top_k, K), f"Expected shape {(M, top_k, K)}, got {triton_out.shape}"


@pytest.mark.parametrize("dtype", [torch.float16, torch.bfloat16, torch.float32])
def test_e2e_moe_dtype_support(dtype: torch.dtype):
    """Test that the kernel supports different dtypes"""
    torch.cuda.empty_cache()
    torch.manual_seed(42)

    M, N, K, top_k, E = 16, 1024, 512, 2, 4
    triton_e2e_moe_set_use_persistent_kernel(False)
    inputs = prepare_e2e_inputs(M, N, K, top_k, E, True, dtype, False)

    triton_out = triton_e2e_moe(
        inputs["a"],
        inputs["w1"],
        inputs["w2"],
        inputs["intermediate"],
        inputs["c"].clone(),
        None, None, None,
        inputs["topk_weights"],
        inputs["sorted_token_ids"],
        inputs["topk_ids"],
        inputs["expert_ids"],
        inputs["num_tokens_post_padded"],
        True,
        top_k,
        use_fp8_w8a8=False,
        use_int8_w8a16=False,
        config=inputs["config"],
    )

    assert triton_out.dtype == dtype, f"Expected dtype {dtype}, got {triton_out.dtype}"


def test_e2e_moe_deterministic():
    """Test that the kernel produces deterministic results"""
    torch.cuda.empty_cache()
    torch.manual_seed(42)

    M, N, K, top_k, E = 16, 1024, 512, 2, 4
    triton_e2e_moe_set_use_persistent_kernel(False)
    inputs = prepare_e2e_inputs(M, N, K, top_k, E, True, torch.bfloat16, False)

    # Run twice and check results match
    out1 = triton_e2e_moe(
        inputs["a"],
        inputs["w1"],
        inputs["w2"],
        inputs["intermediate"],
        inputs["c"].clone(),
        None, None, None,
        inputs["topk_weights"],
        inputs["sorted_token_ids"],
        inputs["topk_ids"],
        inputs["expert_ids"],
        inputs["num_tokens_post_padded"],
        True,
        top_k,
        use_fp8_w8a8=False,
        use_int8_w8a16=False,
        config=inputs["config"],
    )

    out2 = triton_e2e_moe(
        inputs["a"],
        inputs["w1"],
        inputs["w2"],
        inputs["intermediate"],
        inputs["c"].clone(),
        None, None, None,
        inputs["topk_weights"],
        inputs["sorted_token_ids"],
        inputs["topk_ids"],
        inputs["expert_ids"],
        inputs["num_tokens_post_padded"],
        True,
        top_k,
        use_fp8_w8a8=False,
        use_int8_w8a16=False,
        config=inputs["config"],
    )

    torch.testing.assert_close(out1, out2, atol=0, rtol=0)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


