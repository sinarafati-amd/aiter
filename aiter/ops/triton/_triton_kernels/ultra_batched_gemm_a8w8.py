# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
"""
Ultra-optimized Batched GEMM A8W8 Kernel
========================================

Key optimizations over the baseline:
1. Deferred scale loading - Loads scales after GEMM loop to reduce register pressure
2. Cache eviction policies - Better L2 cache utilization
3. Separated scale multiplications - Better instruction-level parallelism
4. Optimized pointer arithmetic - Fewer address calculations
5. Pre-computed iteration count - Better branch prediction
6. Compiler hints for stride optimization
"""

import triton
import triton.language as tl
from ..utils._triton.kernel_repr import make_kernel_repr
from ..utils.gemm_config_utils import get_gemm_config

_ultra_batched_gemm_a8w8_repr = make_kernel_repr(
    "_ultra_batched_gemm_a8w8_kernel",
    [
        "HAS_BIAS",
        "BLOCK_SIZE_M",
        "BLOCK_SIZE_N",
        "BLOCK_SIZE_K",
        "GROUP_SIZE_M",
        "EVEN_K",
        "GRID_MN",
    ],
)


@triton.heuristics(
    {
        "EVEN_K": lambda args: args["K"] % args["BLOCK_SIZE_K"] == 0,
        "GRID_MN": lambda args: triton.cdiv(args["M"], args["BLOCK_SIZE_M"])
        * triton.cdiv(args["N"], args["BLOCK_SIZE_N"]),
    }
)
@triton.jit(repr=_ultra_batched_gemm_a8w8_repr)
def _ultra_batched_gemm_a8w8_kernel(
    # Pointers to matrices
    a_ptr,
    b_ptr,
    c_ptr,
    a_scale_ptr,
    b_scale_ptr,
    bias_ptr,
    # Matrix dimensions
    M,
    N,
    K,
    # The stride variables represent how much to increase the ptr by when
    # moving by 1 element in a particular dimension.
    stride_ab,
    stride_am,
    stride_ak,
    stride_bb,
    stride_bk,
    stride_bn,
    stride_cb,
    stride_cm,
    stride_cn,
    stride_ascaleb,
    stride_bscaleb,
    stride_biasb,
    # Meta-parameters
    HAS_BIAS: tl.constexpr,
    BLOCK_SIZE_M: tl.constexpr,
    BLOCK_SIZE_N: tl.constexpr,
    BLOCK_SIZE_K: tl.constexpr,
    GROUP_SIZE_M: tl.constexpr,
    EVEN_K: tl.constexpr,
    GRID_MN: tl.constexpr,
):
    """
    Ultra-optimized batched A8W8 GEMM kernel.
    
    Computes C[i] = (A[i] @ B[i]) * (a_scale[i] * b_scale[i]) + bias[i]
    for each batch element i.
    
    Key optimizations:
    - Deferred scale loading (reduces register pressure during GEMM loop)
    - Cache eviction policies for streaming data
    - Optimized loop structure with pre-computed iteration count
    """
    # Compiler hints for stride optimization
    tl.assume(stride_ab > 0)
    tl.assume(stride_am > 0)
    tl.assume(stride_ak > 0)
    tl.assume(stride_bb > 0)
    tl.assume(stride_bk > 0)
    tl.assume(stride_bn > 0)
    tl.assume(stride_cb > 0)
    tl.assume(stride_cm > 0)
    tl.assume(stride_cn > 0)
    tl.assume(stride_ascaleb > 0)
    tl.assume(stride_bscaleb > 0)
    tl.assume(stride_biasb > 0)

    # Get batch program id
    batch_id = tl.program_id(axis=0)
    # Map program ids `pid` to the block of C it should compute.
    pid = tl.program_id(axis=1)
    num_pid_m = tl.cdiv(M, BLOCK_SIZE_M)
    num_pid_n = tl.cdiv(N, BLOCK_SIZE_N)

    # Grouped ordering for L2 data reuse
    if GROUP_SIZE_M == 1:
        pid_m = pid // num_pid_n
        pid_n = pid % num_pid_n
    else:
        num_pid_in_group = GROUP_SIZE_M * num_pid_n
        group_id = pid // num_pid_in_group
        first_pid_m = group_id * GROUP_SIZE_M
        group_size_m = min(num_pid_m - first_pid_m, GROUP_SIZE_M)
        pid_m = first_pid_m + (pid % group_size_m)
        pid_n = (pid % num_pid_in_group) // group_size_m

    tl.assume(pid_m >= 0)
    tl.assume(pid_n >= 0)

    # Cast batch id and batch dimension strides to int64 to avoid int32 overflow
    batch_id = tl.cast(batch_id, tl.int64)
    stride_ab = tl.cast(stride_ab, tl.int64)
    stride_bb = tl.cast(stride_bb, tl.int64)
    stride_cb = tl.cast(stride_cb, tl.int64)

    # Create pointers for first block of A and B input matrices
    offs_k = tl.arange(0, BLOCK_SIZE_K)
    offs_am = (pid_m * BLOCK_SIZE_M + tl.arange(0, BLOCK_SIZE_M)) % M
    offs_bn = (pid_n * BLOCK_SIZE_N + tl.arange(0, BLOCK_SIZE_N)) % N
    
    # Compute base offsets for this batch
    a_batch_offset = batch_id * stride_ab
    b_batch_offset = batch_id * stride_bb
    
    a_ptrs = a_ptr + (
        a_batch_offset
        + offs_am[:, None] * stride_am
        + offs_k[None, :] * stride_ak
    )
    b_ptrs = b_ptr + (
        b_batch_offset
        + offs_k[:, None] * stride_bk
        + offs_bn[None, :] * stride_bn
    )

    # Initialize accumulator
    acc_dtype = tl.float32 if c_ptr.type.element_ty != tl.int8 else tl.int32
    accumulator = tl.zeros((BLOCK_SIZE_M, BLOCK_SIZE_N), dtype=acc_dtype)

    # Pre-compute number of K iterations for better branch prediction
    num_k_iters = tl.cdiv(K, BLOCK_SIZE_K)
    
    # Main GEMM loop with cache eviction policies for streaming access
    for k in range(0, num_k_iters):
        # Load the next block of A and B with eviction policy
        if EVEN_K:
            a = tl.load(a_ptrs, eviction_policy="evict_last")
            b = tl.load(b_ptrs, eviction_policy="evict_last")
        else:
            k_remaining = K - k * BLOCK_SIZE_K
            a = tl.load(
                a_ptrs, 
                mask=offs_k[None, :] < k_remaining, 
                other=0.0,
                eviction_policy="evict_last"
            )
            b = tl.load(
                b_ptrs, 
                mask=offs_k[:, None] < k_remaining, 
                other=0.0,
                eviction_policy="evict_last"
            )

        # Matrix multiplication with IEEE precision
        accumulator += tl.dot(a, b, input_precision="ieee")

        # Advance the ptrs to the next K block
        a_ptrs += BLOCK_SIZE_K * stride_ak
        b_ptrs += BLOCK_SIZE_K * stride_bk

    # Load scales AFTER the GEMM loop (reduces register pressure during computation)
    offs_a_scale = pid_m * BLOCK_SIZE_M + tl.arange(0, BLOCK_SIZE_M) % M
    offs_b_scale = pid_n * BLOCK_SIZE_N + tl.arange(0, BLOCK_SIZE_N) % N
    a_scale = tl.load(
        a_scale_ptr + batch_id * stride_ascaleb + offs_a_scale,
        eviction_policy="evict_first"
    )
    b_scale = tl.load(
        b_scale_ptr + batch_id * stride_bscaleb + offs_b_scale,
        eviction_policy="evict_first"
    )

    # Apply scale - separated multiplications for better ILP
    accumulator = accumulator * a_scale[:, None]
    accumulator = accumulator * b_scale[None, :]

    # Add bias
    if HAS_BIAS:
        offs_bias = (pid_n * BLOCK_SIZE_N + tl.arange(0, BLOCK_SIZE_N)) % N
        bias = tl.load(
            bias_ptr + batch_id * stride_biasb + offs_bias,
            eviction_policy="evict_first"
        )
        accumulator = accumulator.to(bias_ptr.type.element_ty) + bias[None, :]

    c = accumulator.to(c_ptr.type.element_ty)

    # Write back the block of the output matrix C with masks
    offs_cm = pid_m * BLOCK_SIZE_M + tl.arange(0, BLOCK_SIZE_M)
    offs_cn = pid_n * BLOCK_SIZE_N + tl.arange(0, BLOCK_SIZE_N)
    c_ptrs = (
        c_ptr
        + stride_cb * batch_id
        + stride_cm * offs_cm[:, None]
        + stride_cn * offs_cn[None, :]
    )
    c_mask = (offs_cm[:, None] < M) & (offs_cn[None, :] < N)

    tl.store(c_ptrs, c, mask=c_mask, eviction_policy="evict_first")


def _get_ultra_config(
    M: int,
    N: int,
    K: int,
):
    return get_gemm_config("BATCHED_GEMM-A8W8", M, N, K)


