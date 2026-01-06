# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.

"""
Optimized MoE Kernel Wrapper

This module provides an optimized version of the fused_moe function with:
1. Larger block sizes for better compute efficiency
2. Improved memory access patterns
3. Better tuned configurations for different batch sizes
"""

import torch
import triton
import triton.language as tl
from typing import Any, Dict, Optional, List
from aiter.ops.triton.utils.device_info import get_num_xcds
from aiter.ops.triton._triton_kernels.moe_op_optimized import (
    _fused_moe_kernel_optimized,
    _fused_moe_persistent_kernel_optimized,
)


_USE_MOE_PERSISTENT_KERNEL = False


def moe_optimized_set_use_persistent_kernel(value: bool):
    global _USE_MOE_PERSISTENT_KERNEL
    _USE_MOE_PERSISTENT_KERNEL = value


def get_optimized_config(M: int, N: int, K: int) -> Dict[str, int]:
    """
    Get optimized configuration based on problem size.
    
    Key optimizations:
    - Larger BLOCK_SIZE_K (64 or 128) reduces loop overhead
    - Larger BLOCK_SIZE_N for better N-dimension parallelism
    - Tuned GROUP_SIZE_M for L2 cache reuse
    """
    if M <= 4:
        # Small batch: prioritize latency
        return {
            "BLOCK_SIZE_M": 16,
            "BLOCK_SIZE_N": 128,
            "BLOCK_SIZE_K": 64,
            "GROUP_SIZE_M": 1,
        }
    elif M <= 32:
        # Medium batch: balance between occupancy and efficiency
        return {
            "BLOCK_SIZE_M": 32,
            "BLOCK_SIZE_N": 128,
            "BLOCK_SIZE_K": 64,
            "GROUP_SIZE_M": 4,
        }
    elif M <= 128:
        # Larger batch: optimize for throughput
        return {
            "BLOCK_SIZE_M": 64,
            "BLOCK_SIZE_N": 128,
            "BLOCK_SIZE_K": 64,
            "GROUP_SIZE_M": 8,
        }
    else:
        # Large batch: maximum throughput
        return {
            "BLOCK_SIZE_M": 128,
            "BLOCK_SIZE_N": 128,
            "BLOCK_SIZE_K": 64,
            "GROUP_SIZE_M": 8,
        }


def fused_moe_optimized(
    A: torch.Tensor,
    B: torch.Tensor,
    C: torch.Tensor,
    A_scale: Optional[torch.Tensor],
    B_scale: Optional[torch.Tensor],
    B_zp: Optional[torch.Tensor],
    topk_weights: torch.Tensor,
    topk_ids: torch.Tensor,
    sorted_token_ids: torch.Tensor,
    expert_ids: torch.Tensor,
    num_tokens_post_padded: torch.Tensor,
    mul_routed_weight: bool,
    top_k: int,
    compute_type: tl.dtype,
    use_fp8_w8a8: bool,
    use_int8_w8a16: bool,
    use_int4_w4a16: bool,
    block_shape: Optional[List[int]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Optimized Fused Mixture-of-Experts (MoE) computation.
    
    This version uses larger block sizes and optimized memory access patterns
    for improved performance, especially for medium to large batch sizes.
    
    Args:
        A (torch.Tensor): Input activations with shape (num_tokens, hidden_dim).
        B (torch.Tensor): Expert weights with shape (num_experts, hidden_dim, intermediate_dim).
        C (torch.Tensor): Output tensor with shape (num_tokens, top_k, intermediate_dim).
        A_scale (Optional[torch.Tensor]): Scale for A in FP8 mode.
        B_scale (Optional[torch.Tensor]): Scale for B for quantized modes.
        B_zp (Optional[torch.Tensor]): Zero point for B (not used in optimized version).
        topk_weights (torch.Tensor): Routing weights for top-k experts.
        topk_ids (torch.Tensor): Top-k expert IDs per token.
        sorted_token_ids (torch.Tensor): Token IDs sorted by expert assignment.
        expert_ids (torch.Tensor): Expert ID for each sorted token.
        num_tokens_post_padded (torch.Tensor): Total tokens after padding.
        mul_routed_weight (bool): Multiply output by routing weights.
        top_k (int): Number of experts per token.
        compute_type (tl.dtype): Computation dtype for accumulation.
        use_fp8_w8a8 (bool): Use FP8 quantization.
        use_int8_w8a16 (bool): Use INT8 weights.
        use_int4_w4a16 (bool): Use INT4 weights (falls back to original kernel).
        block_shape (Optional[List[int]]): Block shape for grouped quantization.
        config (Optional[Dict[str, Any]]): Override kernel tuning parameters.
    
    Returns:
        None. Results written in-place to C.
    """
    
    # INT4 not supported in optimized version - this requires special handling
    if use_int4_w4a16:
        raise NotImplementedError(
            "INT4 quantization not yet supported in optimized kernel. "
            "Use the original fused_moe function instead."
        )
    
    assert topk_weights.stride(1) == 1
    assert sorted_token_ids.stride(0) == 1
    
    M = A.shape[0]
    N = B.shape[1]
    K = A.shape[1]
    
    # Get optimized config if not provided
    if config is None:
        config = get_optimized_config(M, N, K)
    
    # Validate FP8 setup
    if use_fp8_w8a8:
        assert B_scale is not None
        if block_shape is not None:
            assert len(block_shape) == 2
            block_n, block_k = block_shape[0], block_shape[1]
            assert triton.cdiv(A.shape[-1], block_k) == A_scale.shape[-1]
            assert triton.cdiv(B.shape[-2], block_n) == B_scale.shape[-2]
            assert triton.cdiv(B.shape[-1], block_k) == B_scale.shape[-1]
    elif use_int8_w8a16:
        assert B_scale is not None
        assert block_shape is None or block_shape[0] == 0
    else:
        assert A_scale is None
        assert B_scale is None
    
    EM = sorted_token_ids.shape[0]
    
    # Optimize for small batch sizes
    if A.shape[0] < config["BLOCK_SIZE_M"]:
        EM = min(sorted_token_ids.shape[0], A.shape[0] * top_k * config["BLOCK_SIZE_M"])
    
    if _USE_MOE_PERSISTENT_KERNEL:
        NUM_SMS = torch.cuda.get_device_properties("cuda").multi_processor_count * 2

        grid = lambda META: (
            min(
                NUM_SMS,
                triton.cdiv(sorted_token_ids.shape[0], META["BLOCK_SIZE_M"])
                * triton.cdiv(B.shape[1], META["BLOCK_SIZE_N"]),
            ),
        )

        _fused_moe_persistent_kernel_optimized[grid](
            A,
            B,
            C,
            A_scale,
            B_scale,
            topk_weights,
            sorted_token_ids,
            expert_ids,
            num_tokens_post_padded,
            B.shape[1],
            A.shape[1],
            topk_ids.numel(),
            A.stride(0),
            A.stride(1),
            B.stride(0),
            B.stride(2),
            B.stride(1),
            C.stride(1),
            C.stride(2),
            A_scale.stride(0) if A_scale is not None and A_scale.ndim == 2 else 0,
            A_scale.stride(1) if A_scale is not None and A_scale.ndim == 2 else 0,
            B_scale.stride(0) if B_scale is not None and B_scale.ndim >= 2 else 0,
            B_scale.stride(2) if B_scale is not None and B_scale.ndim == 3 else 0,
            B_scale.stride(1) if B_scale is not None and B_scale.ndim >= 2 else 0,
            0 if block_shape is None else block_shape[0],
            0 if block_shape is None else block_shape[1],
            NUM_SMS=NUM_SMS,
            MUL_ROUTED_WEIGHT=mul_routed_weight,
            top_k=top_k,
            compute_type=compute_type,
            use_fp8_w8a8=use_fp8_w8a8,
            use_int8_w8a16=use_int8_w8a16,
            NUM_XCDS=get_num_xcds(),
            **config,
        )
    else:
        grid = lambda META: (
            triton.cdiv(EM, META["BLOCK_SIZE_M"])
            * triton.cdiv(B.shape[1], META["BLOCK_SIZE_N"]),
        )
        
        _fused_moe_kernel_optimized[grid](
            A,
            B,
            C,
            A_scale,
            B_scale,
            topk_weights,
            sorted_token_ids,
            expert_ids,
            num_tokens_post_padded,
            B.shape[1],
            A.shape[1],
            topk_ids.numel(),
            A.stride(0),
            A.stride(1),
            B.stride(0),
            B.stride(2),
            B.stride(1),
            C.stride(1),
            C.stride(2),
            A_scale.stride(0) if A_scale is not None and A_scale.ndim == 2 else 0,
            A_scale.stride(1) if A_scale is not None and A_scale.ndim == 2 else 0,
            B_scale.stride(0) if B_scale is not None and B_scale.ndim >= 2 else 0,
            B_scale.stride(2) if B_scale is not None and B_scale.ndim == 3 else 0,
            B_scale.stride(1) if B_scale is not None and B_scale.ndim >= 2 else 0,
            0 if block_shape is None else block_shape[0],
            0 if block_shape is None else block_shape[1],
            MUL_ROUTED_WEIGHT=mul_routed_weight,
            top_k=top_k,
            compute_type=compute_type,
            use_fp8_w8a8=use_fp8_w8a8,
            use_int8_w8a16=use_int8_w8a16,
            NUM_XCDS=get_num_xcds(),
            **config,
        )


