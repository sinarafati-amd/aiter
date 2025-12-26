# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
#
# Ultra-Optimized AllReduce Wrapper
#
# This module provides optimized wrappers around the actual AllReduce implementations:
# 1. Iris-based Triton communication (for GPU-initiated communication)
# 2. Custom AllReduce (for compiled HIP/CUDA kernels)
#
# Note: AllReduce is a multi-GPU operation. This module provides:
# - Real implementations when multi-GPU context is available
# - Reference implementations for single-GPU testing/benchmarking

import torch
from torch import Tensor
from typing import Optional, TYPE_CHECKING
import logging

logger = logging.getLogger("aiter")

# Check for Iris availability
try:
    from .comms import IrisCommContext, reduce_scatter, all_gather
    from .comms import IRIS_COMM_AVAILABLE
except ImportError:
    IRIS_COMM_AVAILABLE = False
    IrisCommContext = None

# Check for custom_all_reduce availability
try:
    from ..custom_all_reduce import all_reduce_asm_, all_reduce_rmsnorm_
    CUSTOM_AR_AVAILABLE = True
except ImportError:
    CUSTOM_AR_AVAILABLE = False


def ultra_all_reduce_iris(
    input_tensor: Tensor,
    ctx: "IrisCommContext",
    block_m: int = 16,
    block_n: int = 64,
) -> Tensor:
    """
    Ultra-optimized AllReduce using Iris (reduce-scatter + all-gather).
    
    This performs a real AllReduce operation using GPU-initiated communication.
    Requires Iris library and multi-GPU setup.
    
    Args:
        input_tensor: Input tensor in Iris shared memory [M, N]
        ctx: Iris communication context
        block_m: Block size for M dimension
        block_n: Block size for N dimension
        
    Returns:
        AllReduced tensor [M, N]
    """
    if not IRIS_COMM_AVAILABLE:
        raise RuntimeError("Iris library not available. Install iris for multi-GPU AllReduce.")
    
    if not ctx.is_initialized:
        raise RuntimeError("Iris context not initialized. Use IrisCommContext as context manager.")
    
    # AllReduce = ReduceScatter + AllGather
    # Step 1: Reduce-scatter (sum and scatter along M)
    reduced_shard = reduce_scatter(input_tensor, ctx, block_m=block_m, block_n=block_n)
    
    # Step 2: All-gather (gather all shards)
    result = all_gather(reduced_shard, ctx, block_m=block_m, block_n=block_n)
    
    return result


def ultra_all_reduce_custom(
    input_tensor: Tensor,
    ca_ptr: int,
    signal: Tensor,
    buffer: Tensor,
    is_capturing: bool = False,
) -> Tensor:
    """
    Ultra-optimized AllReduce using custom HIP/CUDA kernels.
    
    This uses the pre-compiled custom_all_reduce kernels for high performance.
    Requires distributed environment to be initialized.
    
    Args:
        input_tensor: Input tensor [M, N]
        ca_ptr: Custom AllReduce pointer from init_custom_ar
        signal: Signal tensor for synchronization
        buffer: Buffer tensor for communication
        is_capturing: Whether CUDA graph is capturing
        
    Returns:
        AllReduced tensor [M, N]
    """
    if not CUSTOM_AR_AVAILABLE:
        raise RuntimeError("custom_all_reduce not available.")
    
    return all_reduce_asm_(input_tensor, ca_ptr, signal, buffer, is_capturing)


def ultra_all_reduce(
    input_tensor: Tensor,
    ctx: Optional["IrisCommContext"] = None,
    ca_ptr: Optional[int] = None,
    signal: Optional[Tensor] = None,
    buffer: Optional[Tensor] = None,
    backend: str = "auto",
) -> Tensor:
    """
    Ultra-optimized AllReduce with automatic backend selection.
    
    This function automatically selects the best available backend:
    1. Custom AllReduce (fastest, compiled HIP/CUDA)
    2. Iris-based (GPU-initiated communication via Triton)
    3. torch.distributed fallback
    
    Args:
        input_tensor: Input tensor [M, N]
        ctx: Iris context (required for Iris backend)
        ca_ptr: Custom AllReduce pointer (required for custom backend)
        signal: Signal tensor (required for custom backend)
        buffer: Buffer tensor (required for custom backend)
        backend: "auto", "iris", "custom", or "torch"
        
    Returns:
        AllReduced tensor [M, N]
    """
    # Auto-select backend
    if backend == "auto":
        if ca_ptr is not None and signal is not None and buffer is not None:
            backend = "custom"
        elif ctx is not None and IRIS_COMM_AVAILABLE:
            backend = "iris"
        else:
            backend = "torch"
    
    if backend == "custom":
        if not CUSTOM_AR_AVAILABLE:
            raise RuntimeError("Custom AllReduce not available")
        return ultra_all_reduce_custom(input_tensor, ca_ptr, signal, buffer)
    
    elif backend == "iris":
        if not IRIS_COMM_AVAILABLE:
            raise RuntimeError("Iris not available")
        if ctx is None:
            raise ValueError("ctx required for Iris backend")
        return ultra_all_reduce_iris(input_tensor, ctx)
    
    elif backend == "torch":
        # Fallback to torch.distributed
        import torch.distributed as dist
        if not dist.is_initialized():
            # Single GPU - return input as-is (no-op for testing)
            logger.warning("torch.distributed not initialized. Returning input unchanged.")
            return input_tensor.clone()
        
        output = input_tensor.clone()
        dist.all_reduce(output, op=dist.ReduceOp.SUM)
        return output
    
    else:
        raise ValueError(f"Unknown backend: {backend}")


# ============================================================================
# Single-GPU Reference Implementation for Benchmarking
# ============================================================================
# For single-GPU benchmarking of computational overhead, we provide a
# reference implementation that simulates the memory access patterns
# of AllReduce without actual communication.

def ultra_all_reduce_reference(
    input_tensor: Tensor,
    world_size: int = 8,
) -> Tensor:
    """
    Reference AllReduce for single-GPU benchmarking.
    
    This simulates the computational pattern of AllReduce (sum reduction)
    without actual multi-GPU communication. Useful for:
    - Measuring compute overhead
    - Testing fusion benefits
    - Correctness verification
    
    Args:
        input_tensor: Input tensor [M, N]
        world_size: Simulated world size (multiplies by this factor)
        
    Returns:
        Tensor with same shape as input (scaled by world_size)
    """
    # Simulate the reduction by multiplying (as if world_size copies were summed)
    return input_tensor * world_size


__all__ = [
    "ultra_all_reduce",
    "ultra_all_reduce_iris", 
    "ultra_all_reduce_custom",
    "ultra_all_reduce_reference",
    "IRIS_COMM_AVAILABLE",
    "CUSTOM_AR_AVAILABLE",
]
