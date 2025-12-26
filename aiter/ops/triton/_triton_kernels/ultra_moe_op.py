# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
#
# Ultra-Optimized MoE Kernel
# Optimizations:
# 1. Cache eviction policies for streaming data patterns
# 2. Pre-computed offset values
# 3. Optimized pointer arithmetic
# 4. Compiler stride hints

import triton
import triton.language as tl
from ..utils._triton.pid_preprocessing import pid_grid, remap_xcd
from ..utils._triton.moe_common import _write_zeros_to_output
from ..utils._triton.kernel_repr import make_kernel_repr


_ultra_fused_moe_kernel_repr = make_kernel_repr(
    "_ultra_fused_moe_kernel",
    [
        "group_n",
        "group_k",
        "BLOCK_SIZE_M",
        "BLOCK_SIZE_N",
        "BLOCK_SIZE_K",
        "GROUP_SIZE_M",
        "EVEN_K",
        "MUL_ROUTED_WEIGHT",
        "top_k",
        "compute_type",
        "use_fp8_w8a8",
        "use_int8_w8a16",
        "NUM_XCDS",
    ],
)


@triton.heuristics(
    {
        "EVEN_K": lambda args: args["K"] % args["BLOCK_SIZE_K"] == 0,
    }
)
@triton.jit(repr=_ultra_fused_moe_kernel_repr)
def _ultra_fused_moe_kernel(
    # Pointers to matrices
    a_ptr,
    b_ptr,
    c_ptr,
    a_scale_ptr,
    b_scale_ptr,
    topk_weights_ptr,
    sorted_token_ids_ptr,
    expert_ids_ptr,
    num_tokens_post_padded_ptr,
    # Matrix dimensions
    N,
    K,
    num_valid_tokens,
    # Strides
    stride_am,
    stride_ak,
    stride_be,
    stride_bk,
    stride_bn,
    stride_cm,
    stride_cn,
    stride_asm,
    stride_ask,
    stride_bse,
    stride_bsk,
    stride_bsn,
    # Block size for block-wise quantization
    group_n: tl.constexpr,
    group_k: tl.constexpr,
    # Meta-parameters
    BLOCK_SIZE_M: tl.constexpr,
    BLOCK_SIZE_N: tl.constexpr,
    BLOCK_SIZE_K: tl.constexpr,
    GROUP_SIZE_M: tl.constexpr,
    EVEN_K: tl.constexpr,
    MUL_ROUTED_WEIGHT: tl.constexpr,
    top_k: tl.constexpr,
    compute_type: tl.constexpr,
    use_fp8_w8a8: tl.constexpr,
    use_int8_w8a16: tl.constexpr,
    NUM_XCDS: tl.constexpr,
):
    """
    Ultra-optimized fused MoE kernel with cache eviction policies.
    """
    pid = tl.program_id(axis=0)
    num_tokens_post_padded = tl.load(num_tokens_post_padded_ptr)

    num_pid_m = tl.cdiv(num_tokens_post_padded, BLOCK_SIZE_M)
    num_pid_n = tl.cdiv(N, BLOCK_SIZE_N)

    GRID_MN = num_pid_n * num_pid_m
    if pid < GRID_MN:
        pid = remap_xcd(pid, GRID_MN, NUM_XCDS)
    else:
        return
    pid_m, pid_n = pid_grid(pid, num_pid_m, num_pid_n, GROUP_SIZE_M)

    # Pre-compute offsets
    offs_token_id = pid_m * BLOCK_SIZE_M + tl.arange(0, BLOCK_SIZE_M).to(tl.int64)
    offs_token = tl.load(sorted_token_ids_ptr + offs_token_id, eviction_policy="evict_last")
    token_mask = offs_token < num_valid_tokens

    off_experts = tl.load(expert_ids_ptr + pid_m).to(tl.int64)
    if off_experts == -1:
        _write_zeros_to_output(
            c_ptr,
            stride_cm,
            stride_cn,
            pid_n,
            N,
            offs_token,
            token_mask,
            BLOCK_SIZE_M,
            BLOCK_SIZE_N,
            compute_type,
        )
        return

    # Pre-compute base pointers
    offs_bn = (pid_n * BLOCK_SIZE_N + tl.arange(0, BLOCK_SIZE_N).to(tl.int64)) % N
    offs_k = tl.arange(0, BLOCK_SIZE_K)
    
    # Pre-compute A and B base addresses
    a_base = a_ptr + offs_token[:, None] // top_k * stride_am
    b_base = b_ptr + off_experts * stride_be + offs_bn[None, :] * stride_bn
    
    a_ptrs = a_base + offs_k[None, :] * stride_ak
    b_ptrs = b_base + offs_k[:, None] * stride_bk

    if use_int8_w8a16:
        b_scale_ptrs = (
            b_scale_ptr + off_experts * stride_bse + offs_bn[None, :] * stride_bsn
        )
        b_scale = tl.load(b_scale_ptrs, eviction_policy="evict_last")

    if use_fp8_w8a8:
        if group_k > 0 and group_n > 0:
            a_scale_ptrs = a_scale_ptr + (offs_token // top_k) * stride_asm
            offs_bsn = offs_bn // group_n
            b_scale_ptrs = (
                b_scale_ptr + off_experts * stride_bse + offs_bsn * stride_bsn
            )
        else:
            a_scale = tl.load(a_scale_ptr, eviction_policy="evict_last")
            b_scale = tl.load(b_scale_ptr + off_experts, eviction_policy="evict_last")

    # Pre-compute loop bound
    num_k_iters = tl.cdiv(K, BLOCK_SIZE_K)
    
    accumulator = tl.zeros((BLOCK_SIZE_M, BLOCK_SIZE_N), dtype=tl.float32)
    
    for k in range(0, num_k_iters):
        # Load A and B with cache hints
        if EVEN_K:
            a = tl.load(a_ptrs, mask=token_mask[:, None], other=0.0, eviction_policy="evict_last")
            b = tl.load(b_ptrs, eviction_policy="evict_last")
        else:
            k_remaining = K - k * BLOCK_SIZE_K
            a = tl.load(
                a_ptrs,
                mask=token_mask[:, None] & (offs_k[None, :] < k_remaining),
                other=0.0,
                eviction_policy="evict_last",
            )
            b = tl.load(b_ptrs, mask=offs_k[:, None] < k_remaining, other=0.0, eviction_policy="evict_last")
        
        # Compute based on quantization mode
        if use_int8_w8a16:
            accumulator = tl.dot(a, b.to(compute_type), acc=accumulator)
        elif use_fp8_w8a8:
            if group_k > 0 and group_n > 0:
                k_start = k * BLOCK_SIZE_K
                offs_ks = k_start // group_k
                a_scale = tl.load(
                    a_scale_ptrs + offs_ks * stride_ask, mask=token_mask, other=0.0,
                    eviction_policy="evict_last"
                )
                b_scale = tl.load(b_scale_ptrs + offs_ks * stride_bsk, eviction_policy="evict_last")
                accumulator += tl.dot(a, b) * a_scale[:, None] * b_scale[None, :]
            else:
                accumulator = tl.dot(a, b, acc=accumulator)
        else:
            accumulator += tl.dot(a, b)
        
        # Advance pointers
        a_ptrs += BLOCK_SIZE_K * stride_ak
        b_ptrs += BLOCK_SIZE_K * stride_bk

    # Apply routing weight if needed
    if MUL_ROUTED_WEIGHT:
        moe_weight = tl.load(topk_weights_ptr + offs_token, mask=token_mask, other=0,
                             eviction_policy="evict_last")
        accumulator = accumulator * moe_weight[:, None]
    
    # Apply final scaling based on quantization mode
    if use_int8_w8a16:
        accumulator = (accumulator * b_scale).to(compute_type)
    elif use_fp8_w8a8:
        if group_k > 0 and group_n > 0:
            accumulator = accumulator.to(compute_type)
        else:
            accumulator = (accumulator * a_scale * b_scale).to(compute_type)
    else:
        accumulator = accumulator.to(compute_type)
    
    # Write output with cache eviction hint
    offs_cn = pid_n * BLOCK_SIZE_N + tl.arange(0, BLOCK_SIZE_N)
    c_ptrs = c_ptr + stride_cm * offs_token[:, None] + stride_cn * offs_cn[None, :]
    c_mask = token_mask[:, None] & (offs_cn[None, :] < N)
    tl.store(c_ptrs, accumulator, mask=c_mask, eviction_policy="evict_first")


_ultra_fused_moe_persistent_kernel_repr = make_kernel_repr(
    "_ultra_fused_moe_persistent_kernel",
    [
        "group_n",
        "group_k",
        "BLOCK_SIZE_M",
        "BLOCK_SIZE_N",
        "BLOCK_SIZE_K",
        "GROUP_SIZE_M",
        "EVEN_K",
        "NUM_SMS",
        "MUL_ROUTED_WEIGHT",
        "top_k",
        "compute_type",
        "use_fp8_w8a8",
        "use_int8_w8a16",
        "NUM_XCDS",
    ],
)


@triton.heuristics(
    {
        "EVEN_K": lambda args: args["K"] % args["BLOCK_SIZE_K"] == 0,
    }
)
@triton.jit(repr=_ultra_fused_moe_persistent_kernel_repr)
def _ultra_fused_moe_persistent_kernel(
    # Pointers to matrices
    a_ptr,
    b_ptr,
    c_ptr,
    a_scale_ptr,
    b_scale_ptr,
    topk_weights_ptr,
    sorted_token_ids_ptr,
    expert_ids_ptr,
    num_tokens_post_padded_ptr,
    # Matrix dimensions
    N,
    K,
    num_valid_tokens,
    # Strides
    stride_am,
    stride_ak,
    stride_be,
    stride_bk,
    stride_bn,
    stride_cm,
    stride_cn,
    stride_asm,
    stride_ask,
    stride_bse,
    stride_bsk,
    stride_bsn,
    # Block size for block-wise quantization
    group_n: tl.constexpr,
    group_k: tl.constexpr,
    # Meta-parameters
    BLOCK_SIZE_M: tl.constexpr,
    BLOCK_SIZE_N: tl.constexpr,
    BLOCK_SIZE_K: tl.constexpr,
    GROUP_SIZE_M: tl.constexpr,
    EVEN_K: tl.constexpr,
    NUM_SMS: tl.constexpr,
    MUL_ROUTED_WEIGHT: tl.constexpr,
    top_k: tl.constexpr,
    compute_type: tl.constexpr,
    use_fp8_w8a8: tl.constexpr,
    use_int8_w8a16: tl.constexpr,
    NUM_XCDS: tl.constexpr,
):
    """
    Ultra-optimized persistent MoE kernel with cache eviction policies.
    """
    start_pid = tl.program_id(axis=0)

    num_tokens_post_padded = tl.load(num_tokens_post_padded_ptr)
    num_pid_m = tl.cdiv(num_tokens_post_padded, BLOCK_SIZE_M)
    num_pid_n = tl.cdiv(N, BLOCK_SIZE_N)
    tile_id = start_pid

    offs_k = tl.arange(0, BLOCK_SIZE_K)
    num_tiles = num_pid_m * num_pid_n
    num_valid_tiles = tl.cdiv((num_tiles - tile_id), NUM_SMS)
    
    # Pre-compute loop bound
    num_k_iters = tl.cdiv(K, BLOCK_SIZE_K)

    for _ in range(0, num_valid_tiles):
        tile_id_remapped = remap_xcd(tile_id, num_tiles, NUM_XCDS)
        pid_m, pid_n = pid_grid(tile_id_remapped, num_pid_m, num_pid_n, GROUP_SIZE_M)

        offs_token_id = pid_m * BLOCK_SIZE_M + tl.arange(0, BLOCK_SIZE_M).to(tl.int64)
        offs_token = tl.load(sorted_token_ids_ptr + offs_token_id, eviction_policy="evict_last")
        token_mask = offs_token < num_valid_tokens

        off_experts = tl.load(expert_ids_ptr + pid_m).to(tl.int64)
        if off_experts == -1:
            _write_zeros_to_output(
                c_ptr,
                stride_cm,
                stride_cn,
                pid_n,
                N,
                offs_token,
                token_mask,
                BLOCK_SIZE_M,
                BLOCK_SIZE_N,
                compute_type,
            )
        else:
            # Pre-compute base pointers
            offs_bn = (pid_n * BLOCK_SIZE_N + tl.arange(0, BLOCK_SIZE_N).to(tl.int64)) % N
            a_base = a_ptr + offs_token[:, None] // top_k * stride_am
            b_base = b_ptr + off_experts * stride_be + offs_bn[None, :] * stride_bn
            
            a_ptrs = a_base + offs_k[None, :] * stride_ak
            b_ptrs = b_base + offs_k[:, None] * stride_bk

            if use_int8_w8a16:
                b_scale_ptrs = (
                    b_scale_ptr + off_experts * stride_bse + offs_bn[None, :] * stride_bsn
                )
                b_scale = tl.load(b_scale_ptrs, eviction_policy="evict_last")

            if use_fp8_w8a8:
                if group_k > 0 and group_n > 0:
                    a_scale_ptrs = a_scale_ptr + (offs_token // top_k) * stride_asm
                    offs_bsn = offs_bn // group_n
                    b_scale_ptrs = (
                        b_scale_ptr + off_experts * stride_bse + offs_bsn * stride_bsn
                    )
                else:
                    a_scale = tl.load(a_scale_ptr, eviction_policy="evict_last")
                    b_scale = tl.load(b_scale_ptr + off_experts, eviction_policy="evict_last")

            accumulator = tl.zeros((BLOCK_SIZE_M, BLOCK_SIZE_N), dtype=tl.float32)

            for k in range(0, num_k_iters):
                if EVEN_K:
                    a = tl.load(a_ptrs, mask=token_mask[:, None], other=0.0, eviction_policy="evict_last")
                    b = tl.load(b_ptrs, eviction_policy="evict_last")
                else:
                    k_remaining = K - k * BLOCK_SIZE_K
                    a = tl.load(
                        a_ptrs,
                        mask=token_mask[:, None] & (offs_k[None, :] < k_remaining),
                        other=0.0,
                        eviction_policy="evict_last",
                    )
                    b = tl.load(
                        b_ptrs, mask=offs_k[:, None] < k_remaining, other=0.0,
                        eviction_policy="evict_last"
                    )
                
                if use_int8_w8a16:
                    accumulator = tl.dot(a, b.to(compute_type), acc=accumulator)
                elif use_fp8_w8a8:
                    if group_k > 0 and group_n > 0:
                        k_start = k * BLOCK_SIZE_K
                        offs_ks = k_start // group_k
                        a_scale = tl.load(
                            a_scale_ptrs + offs_ks * stride_ask,
                            mask=token_mask,
                            other=0.0,
                            eviction_policy="evict_last",
                        )
                        b_scale = tl.load(b_scale_ptrs + offs_ks * stride_bsk, eviction_policy="evict_last")
                        accumulator += tl.dot(a, b) * a_scale[:, None] * b_scale[None, :]
                    else:
                        accumulator = tl.dot(a, b, acc=accumulator)
                else:
                    accumulator += tl.dot(a, b)
                
                a_ptrs += BLOCK_SIZE_K * stride_ak
                b_ptrs += BLOCK_SIZE_K * stride_bk

            if MUL_ROUTED_WEIGHT:
                moe_weight = tl.load(
                    topk_weights_ptr + offs_token, mask=token_mask, other=0,
                    eviction_policy="evict_last"
                )
                accumulator = accumulator * moe_weight[:, None]

            if use_int8_w8a16:
                accumulator = (accumulator * b_scale).to(compute_type)
            elif use_fp8_w8a8:
                if group_k > 0 and group_n > 0:
                    accumulator = accumulator.to(compute_type)
                else:
                    accumulator = (accumulator * a_scale * b_scale).to(compute_type)
            else:
                accumulator = accumulator.to(compute_type)
            
            offs_cn = pid_n * BLOCK_SIZE_N + tl.arange(0, BLOCK_SIZE_N)
            c_ptrs = c_ptr + stride_cm * offs_token[:, None] + stride_cn * offs_cn[None, :]
            c_mask = token_mask[:, None] & (offs_cn[None, :] < N)
            tl.store(c_ptrs, accumulator, mask=c_mask, eviction_policy="evict_first")

        tile_id += NUM_SMS


