# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
#
# Optimized quantization operations with improved performance.

import triton
import triton.language as tl
import torch
from aiter.ops.triton._triton_kernels.quant_optimized import (
    _static_per_tensor_quant_fp8_i8_kernel_optimized,
    _static_per_tensor_quant_fp8_i8_kernel_optimized_v2,
    _dynamic_per_tensor_quant_fp8_i8_fused_kernel_optimized,
    _dynamic_per_tensor_apply_scale_kernel_optimized,
    _dynamic_per_token_quant_fp8_i8_kernel_optimized,
    _mxfp4_quant_op_optimized,
    _dynamic_mxfp4_quant_kernel_optimized,
)
from aiter.ops.triton.utils.logger import AiterTritonLogger

_LOGGER = AiterTritonLogger()


def static_per_tensor_quant_fp8_i8_optimized(
    qx: torch.Tensor, x_in: torch.Tensor, scale_in: torch.Tensor
):
    """
    Optimized version of static per-tensor quantization.
    
    Uses flat memory access pattern for better throughput on contiguous tensors.
    
    Parameters:
    - qx: Output tensor of same shape as x_in. Must be fp8 or int8 dtype and allocated by the caller
    - x_in: Input tensor of shape (M, N).
    - scale_in: Input Scale tensor of shape (1,) and dtype fp32

    Returns:
    - qx: Quantized output values.
    """
    _LOGGER.info(f"STATIC_PER_TENSOR_QUANT_FP8_I8_OPTIMIZED: x={tuple(x_in.shape)}")
    assert scale_in.numel() == 1
    
    # Use flat access pattern for contiguous tensors
    if x_in.is_contiguous():
        num_elements = x_in.numel()
        BLOCK_SIZE = 1024
        grid = lambda meta: (triton.cdiv(num_elements, BLOCK_SIZE),)
        _static_per_tensor_quant_fp8_i8_kernel_optimized_v2[grid](
            qx, x_in, scale_in, num_elements, BLOCK_SIZE=BLOCK_SIZE
        )
    else:
        # Fall back to row-by-row processing for non-contiguous
        rows = x_in.shape[0]
        cols = x_in.shape[1]
        NUM_COL_POW2 = triton.next_power_of_2(cols)
        BLOCK_SIZE_M = 1
        grid = lambda meta: (triton.cdiv(rows, BLOCK_SIZE_M),)
        _static_per_tensor_quant_fp8_i8_kernel_optimized[grid](
            qx, x_in, scale_in, cols, x_in.stride(0),
            NUM_COL_POW2=NUM_COL_POW2, BLOCK_SIZE_M=BLOCK_SIZE_M
        )

    return qx


def dynamic_per_tensor_quant_fp8_i8_optimized(
    qx: torch.Tensor, x_in: torch.Tensor, scale_out: torch.Tensor
):
    """
    Optimized version of dynamic per-tensor quantization.
    
    Uses flat memory access pattern and optimized kernel launch.
    
    Parameters:
    - x_in: Input tensor of shape (M, N).
    - qx: Output tensor of same shape as x_in. Must be fp8 or int8 dtype and allocated by the caller
    - scale_out: Output scale tensor of shape (1,), dtype fp32 and allocated by the caller

    Returns:
    - qx: Quantized output values of shape (M, N) with dtype fp8 or int8
    - scale_out: Single scale value of shape (1,)
    """
    _LOGGER.info(f"DYNAMIC_PER_TENSOR_QUANT_FP8_I8_OPTIMIZED: x={tuple(x_in.shape)}")
    
    num_elements = x_in.numel()
    BLOCK_SIZE = 1024
    
    DTYPE_MAX = (
        torch.finfo(qx.dtype).max
        if torch.is_floating_point(qx)
        else torch.iinfo(qx.dtype).max
    )
    
    # Phase 1: Compute scale
    grid1 = lambda meta: (triton.cdiv(num_elements, BLOCK_SIZE),)
    
    # Initialize scale_out to 0 for atomic max
    scale_out.fill_(0.0)
    
    _dynamic_per_tensor_quant_fp8_i8_fused_kernel_optimized[grid1](
        qx.view(-1), x_in.view(-1), scale_out, num_elements,
        BLOCK_SIZE=BLOCK_SIZE, DTYPE_MAX=DTYPE_MAX
    )
    
    # Phase 2: Apply scale
    _dynamic_per_tensor_apply_scale_kernel_optimized[grid1](
        qx.view(-1), x_in.view(-1), scale_out, num_elements,
        BLOCK_SIZE=BLOCK_SIZE
    )

    return qx, scale_out


def dynamic_per_token_quant_fp8_i8_optimized(
    qx: torch.Tensor,
    x_in: torch.Tensor,
    scale_out: torch.Tensor,
):
    """
    Optimized version of dynamic per-token quantization.
    
    Uses same structure as original (which is already well-optimized).
    
    Parameters:
    - x_in: Input tensor of shape (M, N).
    - qx: Output tensor of same shape as x_in. Must be fp8 dtype and allocated by the caller
    - scale_out: Output scale tensor of shape (M,) dtype fp32 and allocated by the caller

    Returns:
    - qx: Quantized output values.
    - scale_out: Scale tensor of shape (M, )
    """
    _LOGGER.info(f"DYNAMIC_PER_TOKEN_QUANT_FP8_I8_OPTIMIZED: x={tuple(x_in.shape)}")
    rows = x_in.shape[0]
    cols = x_in.shape[1]
    NUM_COL_POW2 = triton.next_power_of_2(cols)
    
    DTYPE_MAX = (
        torch.finfo(qx.dtype).max
        if torch.is_floating_point(qx)
        else torch.iinfo(qx.dtype).max
    )
    
    # One row per program - same as original
    grid = lambda meta: (rows,)
    
    _dynamic_per_token_quant_fp8_i8_kernel_optimized[grid](
        qx,
        scale_out,
        x_in,
        cols,
        x_in.stride(0),
        NUM_COL_POW2=NUM_COL_POW2,
        DTYPE_MAX=DTYPE_MAX,
        BLOCK_SIZE_M=1,  # Not used in simplified kernel
    )

    return qx, scale_out


def dynamic_mxfp4_quant_optimized(
    x: torch.Tensor, scaling_mode: str = "even"
) -> tuple[torch.Tensor, torch.Tensor]:
    """
    Optimized version of MX FP4 quantization.
    
    Uses improved block sizes and memory access patterns.

    Args:
        x: The input tensor, typically fp16 or bf16.
        scaling_mode: The method to calculate MX block scaling.
            - "even" (default): `even_round` in `quark.torch.quantization.utils`.
    Returns:
        A tuple of (x_fp4, blockscale_e8m0).
    """
    _LOGGER.info(f"DYNAMIC_MXFP4_QUANT_OPTIMIZED: x={tuple(x.shape)}")
    M, N = x.shape

    assert (N // 2) % 2 == 0

    MXFP4_QUANT_BLOCK_SIZE = 32
    x_fp4 = torch.empty((M, N // 2), dtype=torch.uint8, device=x.device)
    blockscale_e8m0 = torch.empty(
        ((N + MXFP4_QUANT_BLOCK_SIZE - 1) // MXFP4_QUANT_BLOCK_SIZE, M),
        dtype=torch.uint8,
        device=x.device,
    ).T

    # Optimized block size selection based on tensor dimensions
    if M <= 32:
        NUM_ITER = 1
        BLOCK_SIZE_M = triton.next_power_of_2(M)
        BLOCK_SIZE_N = 32
        NUM_WARPS = 1
        NUM_STAGES = 1
    elif M <= 128:
        NUM_ITER = 2
        BLOCK_SIZE_M = 32
        BLOCK_SIZE_N = 64
        NUM_WARPS = 2
        NUM_STAGES = 2
    else:
        NUM_ITER = 4
        BLOCK_SIZE_M = 64
        BLOCK_SIZE_N = 64
        NUM_WARPS = 4
        NUM_STAGES = 2

        if N <= 16384:
            BLOCK_SIZE_M = 32
            BLOCK_SIZE_N = 128

    # Handle small N values
    if N <= 1024:
        NUM_ITER = 1
        NUM_STAGES = 1
        NUM_WARPS = 4
        BLOCK_SIZE_N = min(256, triton.next_power_of_2(N))
        BLOCK_SIZE_N = max(32, BLOCK_SIZE_N)
        BLOCK_SIZE_M = min(8, triton.next_power_of_2(M))

    grid = (
        triton.cdiv(M, BLOCK_SIZE_M),
        triton.cdiv(N, BLOCK_SIZE_N * NUM_ITER),
    )

    _dynamic_mxfp4_quant_kernel_optimized[grid](
        x,
        x_fp4,
        blockscale_e8m0,
        *x.stride(),
        *x_fp4.stride(),
        *blockscale_e8m0.stride(),
        M=M,
        N=N,
        MXFP4_QUANT_BLOCK_SIZE=MXFP4_QUANT_BLOCK_SIZE,
        SCALING_MODE=0,
        NUM_ITER=NUM_ITER,
        BLOCK_SIZE_M=BLOCK_SIZE_M,
        BLOCK_SIZE_N=BLOCK_SIZE_N,
        NUM_STAGES=NUM_STAGES,
        num_warps=NUM_WARPS,
        waves_per_eu=0,
        num_stages=1,
    )

    return (x_fp4, blockscale_e8m0)

