# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
#
# Ultra-Optimized MoE Kernel Wrapper
# Optimizations:
# 1. Cache eviction policies for streaming data patterns
# 2. Pre-computed offset values
# 3. Optimized pointer arithmetic

from typing import Any, Optional

import torch
import triton

from aiter.ops.triton._triton_kernels.ultra_moe_op import (
    _ultra_fused_moe_kernel,
    _ultra_fused_moe_persistent_kernel,
)
from aiter.ops.triton.utils.moe_config_utils import get_moe_configs


def ultra_fused_moe_triton(
    a: torch.Tensor,  # [num_tokens, hidden_dim]
    b: torch.Tensor,  # [num_experts, hidden_dim, intermediate_dim]
    c: torch.Tensor,  # [num_tokens, intermediate_dim]
    a_scale: Optional[torch.Tensor],
    b_scale: Optional[torch.Tensor],
    topk_weights: torch.Tensor,
    sorted_token_ids: torch.Tensor,
    expert_ids: torch.Tensor,
    num_tokens_post_padded: torch.Tensor,
    mul_routed_weight: bool,
    top_k: int,
    config: dict[str, Any],
    compute_type: tl.dtype,
    use_fp8_w8a8: bool,
    use_int8_w8a16: bool,
    block_shape: Optional[list[int]] = None,
) -> None:
    """
    Ultra-optimized fused MoE kernel wrapper.
    
    Args:
        a: Input activations [num_tokens, hidden_dim]
        b: Expert weights [num_experts, hidden_dim, intermediate_dim]
        c: Output tensor [num_tokens, intermediate_dim]
        a_scale: Activation scale for quantization
        b_scale: Weight scale for quantization
        topk_weights: Routing weights
        sorted_token_ids: Sorted token indices
        expert_ids: Expert indices for each block
        num_tokens_post_padded: Padded token count
        mul_routed_weight: Whether to multiply by routing weight
        top_k: Number of experts per token
        config: Kernel configuration
        compute_type: Computation dtype
        use_fp8_w8a8: Use FP8 quantization
        use_int8_w8a16: Use INT8 weight quantization
        block_shape: Block shape for block-wise quantization
    """
    assert a.is_contiguous()
    assert c.is_contiguous()

    M, K = a.shape
    E, _, N = b.shape

    if a_scale is not None:
        assert a_scale.is_contiguous()
    if b_scale is not None:
        assert b_scale.is_contiguous()

    # Get block-wise quantization parameters
    if block_shape is not None:
        block_k, block_n = block_shape[0], block_shape[1]
    else:
        block_k, block_n = 0, 0

    grid = lambda META: (triton.cdiv(sorted_token_ids.shape[0], META["BLOCK_SIZE_M"]) * triton.cdiv(N, META["BLOCK_SIZE_N"]),)

    _ultra_fused_moe_kernel[grid](
        a,
        b,
        c,
        a_scale,
        b_scale,
        topk_weights,
        sorted_token_ids,
        expert_ids,
        num_tokens_post_padded,
        N,
        K,
        sorted_token_ids.shape[0],
        a.stride(0),
        a.stride(1),
        b.stride(0),
        b.stride(2),
        b.stride(1),
        c.stride(0),
        c.stride(1),
        a_scale.stride(0) if a_scale is not None and a_scale.ndim >= 2 else 0,
        a_scale.stride(1) if a_scale is not None and a_scale.ndim >= 2 else 0,
        b_scale.stride(0) if b_scale is not None and b_scale.ndim >= 2 else 0,
        b_scale.stride(2) if b_scale is not None and b_scale.ndim >= 3 else 0,
        b_scale.stride(1) if b_scale is not None and b_scale.ndim >= 2 else 0,
        block_n,
        block_k,
        MUL_ROUTED_WEIGHT=mul_routed_weight,
        top_k=top_k,
        compute_type=compute_type,
        use_fp8_w8a8=use_fp8_w8a8,
        use_int8_w8a16=use_int8_w8a16,
        **config,
    )


def ultra_fused_moe_persistent_triton(
    a: torch.Tensor,
    b: torch.Tensor,
    c: torch.Tensor,
    a_scale: Optional[torch.Tensor],
    b_scale: Optional[torch.Tensor],
    topk_weights: torch.Tensor,
    sorted_token_ids: torch.Tensor,
    expert_ids: torch.Tensor,
    num_tokens_post_padded: torch.Tensor,
    mul_routed_weight: bool,
    top_k: int,
    config: dict[str, Any],
    compute_type: tl.dtype,
    use_fp8_w8a8: bool,
    use_int8_w8a16: bool,
    num_sms: int,
    block_shape: Optional[list[int]] = None,
) -> None:
    """
    Ultra-optimized persistent fused MoE kernel wrapper.
    """
    assert a.is_contiguous()
    assert c.is_contiguous()

    M, K = a.shape
    E, _, N = b.shape

    if a_scale is not None:
        assert a_scale.is_contiguous()
    if b_scale is not None:
        assert b_scale.is_contiguous()

    if block_shape is not None:
        block_k, block_n = block_shape[0], block_shape[1]
    else:
        block_k, block_n = 0, 0

    grid = (num_sms,)

    _ultra_fused_moe_persistent_kernel[grid](
        a,
        b,
        c,
        a_scale,
        b_scale,
        topk_weights,
        sorted_token_ids,
        expert_ids,
        num_tokens_post_padded,
        N,
        K,
        sorted_token_ids.shape[0],
        a.stride(0),
        a.stride(1),
        b.stride(0),
        b.stride(2),
        b.stride(1),
        c.stride(0),
        c.stride(1),
        a_scale.stride(0) if a_scale is not None and a_scale.ndim >= 2 else 0,
        a_scale.stride(1) if a_scale is not None and a_scale.ndim >= 2 else 0,
        b_scale.stride(0) if b_scale is not None and b_scale.ndim >= 2 else 0,
        b_scale.stride(2) if b_scale is not None and b_scale.ndim >= 3 else 0,
        b_scale.stride(1) if b_scale is not None and b_scale.ndim >= 2 else 0,
        block_n,
        block_k,
        NUM_SMS=num_sms,
        MUL_ROUTED_WEIGHT=mul_routed_weight,
        top_k=top_k,
        compute_type=compute_type,
        use_fp8_w8a8=use_fp8_w8a8,
        use_int8_w8a16=use_int8_w8a16,
        **config,
    )


# Import tl for type hints
import triton.language as tl


