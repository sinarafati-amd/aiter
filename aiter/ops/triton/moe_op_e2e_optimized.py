# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.

"""
Optimized E2E MoE Kernel Wrapper

This module provides an optimized version of the e2e_moe function with:
1. Larger block sizes for better compute efficiency
2. Improved memory access patterns with better K-dimension tiling
3. Better tuned configurations for different batch sizes
4. Reduced atomic contention through smarter access patterns
"""

import torch
import triton
from typing import Any, Dict, Optional

from aiter.ops.triton.utils.types import torch_to_triton_dtype
from aiter.ops.triton.utils.device_info import get_num_xcds
from aiter.ops.triton._triton_kernels.moe_op_e2e_optimized import (
    e2e_moe_kernel_optimized,
)


_PADDING_SIZE = 0


def get_optimized_e2e_config(M: int, N: int, K: int) -> Dict[str, int]:
    """
    Get optimized configuration based on problem size.
    
    Key optimizations:
    - Larger BLOCK_SIZE_K1 reduces loop overhead for first matmul
    - Tuned GROUP_SIZE_M for better L2 cache reuse
    - For larger batches, use conservative K blocks to ensure numerical stability
    """
    if M <= 4:
        # Small batch: prioritize latency
        return {
            "BLOCK_SIZE_M": 32,
            "BLOCK_SIZE_N": 128,
            "BLOCK_SIZE_K1": 64,
            "BLOCK_SIZE_K2": 64,
            "GROUP_SIZE_M": 1,
        }
    elif M <= 16:
        # Small-medium batch: slightly larger K1 for reduced iterations
        return {
            "BLOCK_SIZE_M": 32,
            "BLOCK_SIZE_N": 128,
            "BLOCK_SIZE_K1": 128,  # Larger K1 for fewer loop iterations
            "BLOCK_SIZE_K2": 64,   # Keep K2 conservative for atomic stability
            "GROUP_SIZE_M": 2,
        }
    elif M <= 64:
        # Medium batch: balance between efficiency and stability
        return {
            "BLOCK_SIZE_M": 64,
            "BLOCK_SIZE_N": 128,
            "BLOCK_SIZE_K1": 128,
            "BLOCK_SIZE_K2": 64,  # Conservative K2 for correct atomic accumulation
            "GROUP_SIZE_M": 2,    # Keep GROUP_SIZE_M=2 for stability
        }
    else:
        # Large batch: use conservative settings for numerical stability
        # K1=64 avoids accumulation errors with larger M values
        return {
            "BLOCK_SIZE_M": 64,
            "BLOCK_SIZE_N": 128,
            "BLOCK_SIZE_K1": 64,   # Conservative K1 for stable numerics with larger M
            "BLOCK_SIZE_K2": 64,
            "GROUP_SIZE_M": 2,
        }


def e2e_moe_optimized(
    A: torch.Tensor,
    W1: torch.Tensor,
    W2: torch.Tensor,
    Intermediate: torch.Tensor,
    C: torch.Tensor,
    A_scale: Optional[torch.Tensor],
    W1_scale: Optional[torch.Tensor],
    W2_scale: Optional[torch.Tensor],
    topk_weights: torch.Tensor,
    sorted_token_ids: torch.Tensor,
    topk_ids,
    expert_ids: torch.Tensor,
    num_tokens_post_padded: torch.Tensor,
    mul_routed_weight: bool,
    top_k: int,
    use_fp8_w8a8: bool,
    use_int8_w8a16: bool,
    config: Optional[Dict[str, Any]] = None,
) -> torch.Tensor:
    """
    Optimized End-to-end fused MoE computation with up-projection (W1) and down-projection (W2).

    This version includes the following optimizations:
    - Larger block sizes to reduce loop overhead
    - Better K-dimension tiling to reduce atomic operation count
    - Improved memory access patterns for better cache utilization
    
    Args:
        A (torch.Tensor): Input activations with shape (num_tokens, hidden_dim).
        W1 (torch.Tensor): Up-projection expert weights with shape (num_experts, hidden_dim, intermediate_dim).
        W2 (torch.Tensor): Down-projection expert weights with shape (num_experts, intermediate_dim, hidden_dim).
        Intermediate (torch.Tensor): Intermediate buffer (not used in non-persistent kernel).
        C (torch.Tensor): Output tensor with shape (num_tokens, hidden_dim).
        A_scale (Optional[torch.Tensor]): Scale for A in FP8 mode.
        W1_scale (Optional[torch.Tensor]): Scale for W1 in quantized modes.
        W2_scale (Optional[torch.Tensor]): Scale for W2 in quantized modes.
        topk_weights (torch.Tensor): Routing weights for top-k experts with shape (num_tokens, top_k).
        sorted_token_ids (torch.Tensor): Token IDs sorted by expert assignment.
        topk_ids: Top-k expert IDs per token with shape (num_tokens, top_k).
        expert_ids (torch.Tensor): Expert ID for each sorted token.
        num_tokens_post_padded (torch.Tensor): Total tokens after block-size padding with shape (1,).
        mul_routed_weight (bool): Multiply output by routing weights.
        top_k (int): Number of experts per token.
        use_fp8_w8a8 (bool): Use FP8 quantization for weights and activations.
        use_int8_w8a16 (bool): Use INT8 weights with higher precision activations.
        config (Optional[Dict[str, Any]]): Kernel tuning parameters.

    Returns:
        torch.Tensor: Output tensor with results.
    """
    assert topk_weights.stride(1) == 1
    assert sorted_token_ids.stride(0) == 1

    M = A.shape[0]
    N = W1.shape[1]
    K = A.shape[1] - _PADDING_SIZE

    # Get optimized config if not provided
    if config is None:
        config = get_optimized_e2e_config(M, N, K)

    # Compute effective M dimension
    EM = sorted_token_ids.shape[0]
    if A.shape[0] < config["BLOCK_SIZE_M"]:
        EM = min(sorted_token_ids.shape[0], A.shape[0] * top_k * config["BLOCK_SIZE_M"])

    EVEN_K = K % config["BLOCK_SIZE_K1"] == 0

    stride_cm = C.stride(1)
    dtype = C.dtype
    Out = C.to(torch.float32) if dtype == torch.bfloat16 else C

    grid = lambda META: (
        triton.cdiv(EM, META["BLOCK_SIZE_M"])
        * triton.cdiv(W1.shape[1], META["BLOCK_SIZE_N"]),
    )

    e2e_moe_kernel_optimized[grid](
        A,
        W1,
        W2,
        Out,
        A_scale,
        W1_scale,
        W2_scale,
        A.stride(0),
        A.stride(1),
        W1.stride(0),
        W1.stride(1),
        W1.stride(2),
        W2.stride(0),
        W2.stride(2),
        W2.stride(1),
        stride_cm,
        W1_scale.stride(0) if W1_scale is not None and W1_scale.ndim >= 2 else 0,
        W1_scale.stride(1) if W1_scale is not None and W1_scale.ndim >= 2 else 0,
        W2_scale.stride(0) if W2_scale is not None and W2_scale.ndim >= 2 else 0,
        W1_scale.stride(1) if W2_scale is not None and W2_scale.ndim >= 2 else 0,
        top_k,
        topk_weights,
        sorted_token_ids,
        expert_ids,
        num_tokens_post_padded,
        topk_ids.numel(),
        EM,
        N,
        K,
        EVEN_K,
        MUL_ROUTED_WEIGHT=mul_routed_weight,
        use_fp8_w8a8=use_fp8_w8a8,
        use_int8_w8a16=use_int8_w8a16,
        dtype=torch_to_triton_dtype[dtype],
        NUM_XCDS=get_num_xcds(),
        **config,
    )

    return Out.to(dtype)

