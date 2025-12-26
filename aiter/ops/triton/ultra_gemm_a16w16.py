# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
"""
Ultra-optimized GEMM A16W16 Wrapper
===================================

Key optimizations:
1. Cache eviction policies for streaming matrix access
2. Autotuning with comprehensive configurations
3. XCD remapping for AMD GPUs
4. Compiler stride hints
"""

from typing import Optional
import torch
import triton
from aiter.ops.triton._triton_kernels.ultra_gemm_a16w16_standalone import (
    _ultra_gemm_a16_w16_standalone_kernel,
)
from aiter.ops.triton.utils.logger import AiterTritonLogger

_LOGGER = AiterTritonLogger()


def ultra_gemm_a16w16(
    x,
    w,
    bias: Optional[torch.Tensor] = None,
    dtype: Optional[float] = torch.bfloat16,
    y: Optional[torch.Tensor] = None,
):
    """
    Ultra-optimized 16-bit GEMM with cache eviction policies and autotuning.

    Computes the 16-bit matmul Y = X x W^T

    Key parameters:
    - X: Matrix X with shape (M, K).
    - W: Matrix W with shape (N, K).
    - bias: Vector with shape (N).
    - dtype: Optional parameter to specify bf16 or fp16 datatype. Default is bf16
    - Y: Output Matrix Y with shape (M, N). If None, it's created by this API.

    Returns:
    - Y: The output matrix with shape (M, N).
    """

    _LOGGER.info(f"ULTRA_GEMM_A16W16: x={tuple(x.shape)} w={tuple(w.shape)}")
    
    # Shape checks
    assert x.shape[1] == w.shape[1], "Incompatible matrix shapes."

    M, K = x.shape
    N, K = w.shape
    w = w.T  # Transpose weight matrix
    
    if y is None:
        y = torch.empty((M, N), dtype=dtype, device=x.device)

    # Grid configuration with autotuning
    grid = lambda META: (
        triton.cdiv(M, META["BLOCK_SIZE_M"]) * triton.cdiv(N, META["BLOCK_SIZE_N"]),
    )
    
    # Call kernel with autotuning - parameters are automatically selected
    _ultra_gemm_a16_w16_standalone_kernel[grid](
        x,
        w,
        bias,
        y,
        M,
        N,
        K,
        x.stride(0),
        x.stride(1),
        w.stride(0),
        w.stride(1),
        y.stride(0),
        y.stride(1),
        next_M_2=triton.next_power_of_2(M),
        ADD_BIAS=(bias is not None),
    )

    return y


