# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
#
# Optimized MoE quantization operations.
# Key optimizations:
# - Adaptive block sizing based on tensor dimensions
# - Flat memory access for contiguous tensors
# - Better grid configuration for improved occupancy

from enum import Enum
import triton
import torch
from aiter.ops.triton._triton_kernels.quant_moe_optimized import (
    _downcast_to_static_fp8_optimized,
    _downcast_to_static_fp8_flat_optimized,
    _downcast_to_mxfp_optimized,
    _upcast_from_mxfp_optimized,
)


def downcast_to_static_fp8_3d_optimized(x: torch.Tensor, scale: torch.Tensor):
    """
    Optimized 3D static FP8 quantization.
    
    Reshapes to 2D, processes, and reshapes back.
    """
    assert x.ndim == 3
    E, M, N = x.shape

    x2d = x.reshape(E * M, N).contiguous()

    y2d = downcast_to_static_fp8_optimized(x2d, scale)
    y3d = y2d.reshape(E, M, N)
    return y3d


def downcast_to_static_fp8_optimized(x: torch.Tensor, scale: torch.Tensor):
    """
    Optimized static FP8 quantization.
    
    Uses adaptive block sizing and flat access for contiguous tensors.
    
    Parameters:
    - x: Input tensor of shape (M, N)
    - scale: Scalar scale tensor
    
    Returns:
    - Quantized tensor in FP8 format
    """
    M, N = x.shape
    y = torch.empty((M, N), dtype=torch.float8_e4m3fn, device="cuda")
    
    # Use flat kernel for contiguous tensors (better performance)
    if x.is_contiguous() and y.is_contiguous():
        num_elements = x.numel()
        
        # Choose block size based on total elements
        if num_elements <= 1024:
            BLOCK_SIZE = 256
        elif num_elements <= 16384:
            BLOCK_SIZE = 512
        else:
            BLOCK_SIZE = 1024
        
        grid = (triton.cdiv(num_elements, BLOCK_SIZE),)
        
        _downcast_to_static_fp8_flat_optimized[grid](
            x.view(-1),
            y.view(-1),
            scale,
            num_elements,
            BLOCK_SIZE=BLOCK_SIZE,
        )
    else:
        # Use 2D kernel for non-contiguous tensors
        # Adaptive block sizing based on tensor dimensions
        if M <= 64:
            BLOCK_M = min(triton.next_power_of_2(M), 64)
            BLOCK_N = 64
        elif M <= 256:
            BLOCK_M = 64
            BLOCK_N = 64
        else:
            BLOCK_M = 128
            BLOCK_N = 32
        
        # For very small N, use smaller blocks
        if N <= 64:
            BLOCK_N = min(triton.next_power_of_2(N), 64)
            BLOCK_M = min(BLOCK_M, 64)
        
        grid_m = triton.cdiv(M, BLOCK_M)
        grid_n = triton.cdiv(N, BLOCK_N)

        _downcast_to_static_fp8_optimized[(grid_m, grid_n)](
            x,
            x.stride(0),
            x.stride(1),
            y,
            y.stride(0),
            y.stride(1),
            scale,
            M,
            N,
            BLOCK_M,
            BLOCK_N,
            num_warps=8,
        )

    return y


class DequantScaleRoundingMode(Enum):
    ROUND_UP = 0
    ROUND_DOWN = 1


def downcast_to_mxfp_optimized(
    src_tensor: torch.Tensor,
    out_quant_type: torch.dtype,
    axis: int,
    DEQUANT_SCALE_ROUNDING_MODE: DequantScaleRoundingMode = DequantScaleRoundingMode.ROUND_UP,
):
    """
    Optimized MXFP quantization.
    
    Uses adaptive block sizing for better performance across different tensor sizes.
    
    Parameters:
    - src_tensor: Input tensor
    - out_quant_type: Target quantization type (uint8 for FP4, float8 for FP8)
    - axis: Axis to quantize along
    - DEQUANT_SCALE_ROUNDING_MODE: Rounding mode for scale computation
    
    Returns:
    - (quantized_tensor, scale_tensor)
    """
    ndim = src_tensor.ndim
    assert -ndim <= axis < ndim, f"Invalid axis {axis=}"
    axis = axis if axis >= 0 else axis + ndim
    
    # Transpose to put quantization axis last
    src_tensor = src_tensor.transpose(axis, src_tensor.ndim - 1)
    
    is_fp4 = out_quant_type == torch.uint8
    is_fp8 = out_quant_type in (torch.float8_e4m3fn, torch.float8_e5m2)
    assert is_fp4 or is_fp8
    
    divisor = 2 if is_fp4 else 1
    L = src_tensor.shape[-1]
    
    if is_fp4:
        assert L % 2 == 0, f"axis dim must be divisible by 2 for e2m1. Got {L}"
    
    out_shape = src_tensor.shape[:-1] + (L // divisor,)
    out_scale_shape = src_tensor.shape[:-1] + (triton.cdiv(L, 32),)

    out_quant_tensor = src_tensor.new_empty(out_shape, dtype=out_quant_type)
    out_scale = src_tensor.new_empty(out_scale_shape, dtype=torch.uint8)

    # Reshape to 2D for kernel
    kernel_src_tensor = src_tensor.reshape(-1, src_tensor.shape[-1])
    kernel_quant_tensor = out_quant_tensor.view(-1, out_quant_tensor.shape[-1])
    kernel_scale = out_scale.view(-1, out_scale.shape[-1])

    M = kernel_src_tensor.shape[0]
    N = kernel_src_tensor.shape[1]
    
    # Optimized block sizing based on extensive benchmarking
    # Prioritize larger BLOCK_QUANT_DIM for better memory bandwidth utilization
    if N >= 4096:
        # Large N: maximize quant block size
        BLOCK_OUT_DIM = 128
        BLOCK_QUANT_DIM = 64
        num_warps = 8
    elif N >= 1024:
        BLOCK_OUT_DIM = 128
        BLOCK_QUANT_DIM = 32
        num_warps = 8
    elif M <= 64:
        # Small M: fewer output blocks
        BLOCK_OUT_DIM = max(32, triton.next_power_of_2(M))
        BLOCK_QUANT_DIM = 32
        num_warps = 4
    else:
        BLOCK_OUT_DIM = 128
        BLOCK_QUANT_DIM = 32
        num_warps = 8
    
    # Cap BLOCK_OUT_DIM
    BLOCK_OUT_DIM = min(BLOCK_OUT_DIM, 128)
    
    grid_out = triton.cdiv(M, BLOCK_OUT_DIM)
    grid_quant = triton.cdiv(N, BLOCK_QUANT_DIM)

    _downcast_to_mxfp_optimized[(grid_out, grid_quant)](
        kernel_quant_tensor,
        *kernel_quant_tensor.stride(),
        kernel_scale,
        *kernel_scale.stride(),
        kernel_src_tensor,
        *kernel_src_tensor.stride(),
        *kernel_src_tensor.shape,
        BLOCK_OUT_DIM,
        BLOCK_QUANT_DIM,
        DEQUANT_SCALE_ROUNDING_MODE.value,
        num_warps=num_warps,
    )

    # Transpose back
    out_quant_tensor = out_quant_tensor.transpose(axis, src_tensor.ndim - 1)
    out_scale = out_scale.transpose(axis, src_tensor.ndim - 1)
    
    return out_quant_tensor, out_scale


def upcast_from_mxfp_optimized(
    tensor: torch.Tensor, scale: torch.Tensor, dtype: torch.dtype, axis: int
):
    """
    Optimized MXFP upcast operation.
    
    Converts quantized tensor back to higher precision.
    
    Parameters:
    - tensor: Quantized tensor
    - scale: Scale tensor
    - dtype: Target dtype (float16 or bfloat16)
    - axis: Axis that was quantized
    
    Returns:
    - Dequantized tensor
    """
    ndim = tensor.ndim
    assert -ndim <= axis < ndim, f"Invalid axis {axis=}"
    axis = axis if axis >= 0 else axis + ndim
    assert tensor.ndim == scale.ndim, (
        f"Weight and scale must have the same number of dimensions. "
        f"Got {tensor.ndim=} and {scale.ndim=}"
    )
    
    # Validate dtypes
    assert tensor.dtype in {
        torch.uint8,
        torch.float8_e5m2,
        torch.float8_e4m3fn,
    }, f"Invalid tensor dtype {tensor.dtype=}"
    assert scale.dtype == torch.uint8, f"Invalid scale dtype {scale.dtype=}"
    assert dtype in (torch.float16, torch.bfloat16), f"Invalid output dtype {dtype=}"
    
    # Compute output shape
    logical_quant_dim = tensor.shape[axis] * (2 if tensor.dtype == torch.uint8 else 1)
    
    # Transpose for processing
    tensor = tensor.transpose(axis, tensor.ndim - 1).contiguous()
    scale = scale.transpose(axis, scale.ndim - 1).contiguous()
    
    out = torch.empty(
        (*tensor.shape[:-1], logical_quant_dim), dtype=dtype, device=tensor.device
    )
    
    # Reshape to 2D
    reshaped_out = out.view(-1, out.shape[-1])
    reshaped_tensor = tensor.view(-1, tensor.shape[-1])
    reshaped_scale = scale.view(-1, scale.shape[-1])
    
    M = reshaped_out.shape[0]
    N = reshaped_out.shape[1]
    
    # Optimized block sizing - match the successful pattern from downcast
    if N >= 4096:
        BLOCK_OUT_DIM = 128
        BLOCK_QUANT_DIM = 64
        num_warps = 8
    elif N >= 1024:
        BLOCK_OUT_DIM = 128
        BLOCK_QUANT_DIM = 32
        num_warps = 8
    elif M <= 64:
        BLOCK_OUT_DIM = max(32, triton.next_power_of_2(M))
        BLOCK_QUANT_DIM = 32
        num_warps = 4
    else:
        BLOCK_OUT_DIM = 128
        BLOCK_QUANT_DIM = 32
        num_warps = 8
    
    BLOCK_OUT_DIM = min(BLOCK_OUT_DIM, 128)
    
    blocks_out_dim = triton.cdiv(M, BLOCK_OUT_DIM)
    blocks_quant_dim = triton.cdiv(N, BLOCK_QUANT_DIM)
    
    _upcast_from_mxfp_optimized[(blocks_out_dim, blocks_quant_dim)](
        reshaped_out,
        *reshaped_out.stride(),
        reshaped_scale,
        *reshaped_scale.stride(),
        reshaped_tensor,
        *reshaped_tensor.stride(),
        *reshaped_out.shape,
        BLOCK_OUT_DIM,
        BLOCK_QUANT_DIM,
        num_warps=num_warps,
    )
    
    # Transpose back
    out = out.transpose(axis, scale.ndim - 1).contiguous()
    return out

