# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
#
# Ultra-Fused RMSNorm + AllReduce (simulated) + MXFP4 Quantization Kernel
#
# This kernel fuses three operations into a single pass:
# 1. RMSNorm: Normalize input using root mean square
# 2. AllReduce (simulated): Scale factor for multi-GPU simulation  
# 3. MXFP4 Quantization: Convert to microscale FP4 format
#
# Key optimizations:
# - Zero intermediate memory traffic (all in registers)
# - Single pass over data
# - Vectorized memory access
# - Fused bit manipulation for MXFP4
# - Hardware-tuned for AMD MI300X

import triton
import triton.language as tl


@triton.jit
def _ultra_fused_rmsnorm_allreduce_mxfp4_kernel(
    x_ptr,
    weight_ptr,
    out_fp4_ptr,
    out_scale_ptr,
    out_normalized_ptr,  # Optional: store normalized output
    epsilon,
    allreduce_scale,
    n_rows,
    n_cols,
    stride_x_m,
    stride_x_n,
    stride_out_fp4_m,
    stride_out_fp4_n,
    stride_out_scale_m,
    stride_out_scale_n,
    stride_out_norm_m,
    BLOCK_SIZE_M: tl.constexpr,
    BLOCK_SIZE_N: tl.constexpr,
    MXFP4_QUANT_BLOCK_SIZE: tl.constexpr,
    STORE_NORMALIZED: tl.constexpr,
):
    """
    Ultra-fused kernel: RMSNorm -> AllReduce(simulated) -> MXFP4 Quant
    
    All operations happen in registers with no intermediate memory access.
    """
    pid_m = tl.program_id(0)
    
    # Row indices for this program
    m_offs = pid_m * BLOCK_SIZE_M + tl.arange(0, BLOCK_SIZE_M)
    n_offs = tl.arange(0, BLOCK_SIZE_N)
    
    mask_m = m_offs < n_rows
    mask_n = n_offs < n_cols
    mask = mask_m[:, None] & mask_n[None, :]
    
    # ============= PHASE 1: Load and RMSNorm =============
    # Load input
    x_offs = m_offs[:, None] * stride_x_m + n_offs[None, :] * stride_x_n
    x = tl.load(x_ptr + x_offs, mask=mask, other=0.0, cache_modifier=".cg").to(tl.float32)
    
    # Load weights
    w = tl.load(weight_ptr + n_offs, mask=mask_n, other=0.0).to(tl.float32)
    
    # Compute RMSNorm: x * rsqrt(mean(x^2) + eps) * weight
    x_masked = tl.where(mask, x, 0.0)
    sum_sq = tl.sum(x_masked * x_masked, axis=1, keep_dims=True)
    rsqrt_factor = tl.math.rsqrt((sum_sq / n_cols) + epsilon)
    
    # Apply RMSNorm
    normalized = x * rsqrt_factor * w[None, :]
    
    # ============= PHASE 2: Simulated AllReduce =============
    # In real multi-GPU, this would be the combined result from all GPUs
    # For simulation, we apply the scale factor
    normalized = normalized * allreduce_scale
    
    # Optionally store normalized output (for verification/debugging)
    if STORE_NORMALIZED:
        norm_offs = m_offs[:, None] * stride_out_norm_m + n_offs[None, :]
        tl.store(out_normalized_ptr + norm_offs, normalized.to(out_normalized_ptr.dtype.element_ty), mask=mask)
    
    # ============= PHASE 3: MXFP4 Quantization =============
    # Reshape for block-wise quantization
    NUM_QUANT_BLOCKS: tl.constexpr = BLOCK_SIZE_N // MXFP4_QUANT_BLOCK_SIZE
    qx = normalized.reshape(BLOCK_SIZE_M, NUM_QUANT_BLOCKS, MXFP4_QUANT_BLOCK_SIZE)
    
    # Compute block-wise max for scaling
    amax = tl.max(tl.abs(qx), axis=-1, keep_dims=True)
    
    # Fast power-of-2 rounding using integer bit tricks
    ROUND_MAGIC: tl.constexpr = 0x00200000
    EXP_MANTISSA_CLEAR: tl.constexpr = 0xFF800000
    MBITS_F32: tl.constexpr = 23
    EXP_BIAS_FP32: tl.constexpr = 127
    
    amax_int = amax.to(tl.int32, bitcast=True)
    amax_rounded = ((amax_int + ROUND_MAGIC).to(tl.uint32, bitcast=True) & EXP_MANTISSA_CLEAR)
    
    # Extract scale exponent
    scale_exp_biased = (amax_rounded >> MBITS_F32) - 2
    scale_e8m0_unbiased = scale_exp_biased.to(tl.int32) - EXP_BIAS_FP32
    # Use min/max instead of clamp for int32
    scale_e8m0_unbiased = tl.maximum(scale_e8m0_unbiased, -127)
    scale_e8m0_unbiased = tl.minimum(scale_e8m0_unbiased, 127)
    
    # Block scale in e8m0 format
    bs_e8m0 = (scale_e8m0_unbiased + 127).to(tl.uint8)
    
    # Compute quantization scale
    quant_scale = tl.exp2(-scale_e8m0_unbiased.to(tl.float32))
    
    # Scale input
    qx_scaled = qx * quant_scale
    qx_uint = qx_scaled.to(tl.uint32, bitcast=True)
    
    # Extract and remove sign
    SIGN_MASK: tl.constexpr = 0x80000000
    sign = qx_uint & SIGN_MASK
    qx_uint = qx_uint ^ sign
    
    # FP4 conversion
    qx_fp32 = qx_uint.to(tl.float32, bitcast=True)
    
    MAX_NORMAL: tl.constexpr = 6.0
    MIN_NORMAL: tl.constexpr = 1.0
    is_saturate = qx_fp32 >= MAX_NORMAL
    is_denormal = qx_fp32 < MIN_NORMAL
    
    # Denormal path
    EXP_BIAS_FP4: tl.constexpr = 1
    MBITS_FP4: tl.constexpr = 1
    DENORM_EXP: tl.constexpr = (EXP_BIAS_FP32 - EXP_BIAS_FP4) + (MBITS_F32 - MBITS_FP4) + 1
    DENORM_MAGIC: tl.constexpr = DENORM_EXP << MBITS_F32
    DENORM_MAGIC_FLOAT: tl.constexpr = tl.cast(DENORM_MAGIC, tl.float32, bitcast=True)
    
    denormal_x = (qx_fp32 + DENORM_MAGIC_FLOAT).to(tl.uint32, bitcast=True) - DENORM_MAGIC
    denormal_x = denormal_x.to(tl.uint8)
    
    # Normal path
    mant_odd = (qx_uint >> (MBITS_F32 - MBITS_FP4)) & 1
    # Calculate val_to_add as a Python constant (handled correctly by Triton)
    val_to_add = ((EXP_BIAS_FP4 - EXP_BIAS_FP32) << MBITS_F32) + (1 << 21) - 1
    normal_x = qx_uint + val_to_add
    normal_x = normal_x + mant_odd
    normal_x = (normal_x >> (MBITS_F32 - MBITS_FP4)).to(tl.uint8)
    
    # Merge results
    e2m1_value = tl.full(qx_uint.type.get_block_shapes(), 0x7, dtype=tl.uint8)
    e2m1_value = tl.where(~is_saturate, normal_x, e2m1_value)
    e2m1_value = tl.where(is_denormal, denormal_x, e2m1_value)
    
    # Add sign back
    EBITS_F32: tl.constexpr = 8
    EBITS_FP4: tl.constexpr = 2
    SIGN_SHIFT: tl.constexpr = MBITS_F32 + EBITS_F32 - MBITS_FP4 - EBITS_FP4
    sign_fp4 = (sign >> SIGN_SHIFT).to(tl.uint8)
    e2m1_value = e2m1_value | sign_fp4
    
    # Pack FP4 values
    e2m1_value = e2m1_value.reshape(BLOCK_SIZE_M, NUM_QUANT_BLOCKS, MXFP4_QUANT_BLOCK_SIZE // 2, 2)
    evens, odds = tl.split(e2m1_value)
    x_fp4 = evens | (odds << 4)
    x_fp4 = x_fp4.reshape(BLOCK_SIZE_M, BLOCK_SIZE_N // 2)
    
    # ============= STORE OUTPUTS =============
    # Store FP4 output
    fp4_offs_n = tl.arange(0, BLOCK_SIZE_N // 2)
    fp4_offs = m_offs[:, None] * stride_out_fp4_m + fp4_offs_n[None, :] * stride_out_fp4_n
    fp4_mask = mask_m[:, None] & (fp4_offs_n < (n_cols // 2))[None, :]
    tl.store(out_fp4_ptr + fp4_offs, x_fp4, mask=fp4_mask, cache_modifier=".cs")
    
    # Store block scales
    bs_e8m0_flat = bs_e8m0.reshape(BLOCK_SIZE_M, NUM_QUANT_BLOCKS)
    scale_offs_n = tl.arange(0, NUM_QUANT_BLOCKS)
    scale_offs = m_offs[:, None] * stride_out_scale_m + scale_offs_n[None, :] * stride_out_scale_n
    num_scale_cols = (n_cols + MXFP4_QUANT_BLOCK_SIZE - 1) // MXFP4_QUANT_BLOCK_SIZE
    scale_mask = mask_m[:, None] & (scale_offs_n < num_scale_cols)[None, :]
    tl.store(out_scale_ptr + scale_offs, bs_e8m0_flat, mask=scale_mask, cache_modifier=".cs")


@triton.jit
def _ultra_fused_add_rmsnorm_mxfp4_kernel(
    x_ptr,
    residual_in_ptr,
    residual_out_ptr,
    weight_ptr,
    out_fp4_ptr,
    out_scale_ptr,
    epsilon,
    n_rows,
    n_cols,
    stride_x_m,
    stride_x_n,
    stride_res_m,
    stride_out_fp4_m,
    stride_out_fp4_n,
    stride_out_scale_m,
    stride_out_scale_n,
    BLOCK_SIZE_M: tl.constexpr,
    BLOCK_SIZE_N: tl.constexpr,
    MXFP4_QUANT_BLOCK_SIZE: tl.constexpr,
):
    """
    Fused: residual_add -> RMSNorm -> MXFP4 Quant
    
    Operations:
    1. residual_out = x + residual_in
    2. normalized = RMSNorm(residual_out, weight, epsilon)
    3. (fp4, scale) = MXFP4_Quant(normalized)
    """
    pid_m = tl.program_id(0)
    
    m_offs = pid_m * BLOCK_SIZE_M + tl.arange(0, BLOCK_SIZE_M)
    n_offs = tl.arange(0, BLOCK_SIZE_N)
    
    mask_m = m_offs < n_rows
    mask_n = n_offs < n_cols
    mask = mask_m[:, None] & mask_n[None, :]
    
    # Load inputs
    x_offs = m_offs[:, None] * stride_x_m + n_offs[None, :] * stride_x_n
    x = tl.load(x_ptr + x_offs, mask=mask, other=0.0, cache_modifier=".cg").to(tl.float32)
    
    res_offs = m_offs[:, None] * stride_res_m + n_offs[None, :]
    residual = tl.load(residual_in_ptr + res_offs, mask=mask, other=0.0, cache_modifier=".cg").to(tl.float32)
    
    # Fused add
    added = x + residual
    
    # Store residual out
    tl.store(residual_out_ptr + res_offs, added.to(residual_out_ptr.dtype.element_ty), mask=mask)
    
    # Load weights
    w = tl.load(weight_ptr + n_offs, mask=mask_n, other=0.0).to(tl.float32)
    
    # RMSNorm
    added_masked = tl.where(mask, added, 0.0)
    sum_sq = tl.sum(added_masked * added_masked, axis=1, keep_dims=True)
    rsqrt_factor = tl.math.rsqrt((sum_sq / n_cols) + epsilon)
    normalized = added * rsqrt_factor * w[None, :]
    
    # MXFP4 Quantization (same as above)
    NUM_QUANT_BLOCKS: tl.constexpr = BLOCK_SIZE_N // MXFP4_QUANT_BLOCK_SIZE
    qx = normalized.reshape(BLOCK_SIZE_M, NUM_QUANT_BLOCKS, MXFP4_QUANT_BLOCK_SIZE)
    
    amax = tl.max(tl.abs(qx), axis=-1, keep_dims=True)
    
    ROUND_MAGIC: tl.constexpr = 0x00200000
    EXP_MANTISSA_CLEAR: tl.constexpr = 0xFF800000
    MBITS_F32: tl.constexpr = 23
    EXP_BIAS_FP32: tl.constexpr = 127
    EXP_BIAS_FP4: tl.constexpr = 1
    MBITS_FP4: tl.constexpr = 1
    EBITS_F32: tl.constexpr = 8
    EBITS_FP4: tl.constexpr = 2
    SIGN_MASK: tl.constexpr = 0x80000000
    
    amax_int = amax.to(tl.int32, bitcast=True)
    amax_rounded = ((amax_int + ROUND_MAGIC).to(tl.uint32, bitcast=True) & EXP_MANTISSA_CLEAR)
    scale_exp_biased = (amax_rounded >> MBITS_F32) - 2
    scale_e8m0_unbiased = scale_exp_biased.to(tl.int32) - EXP_BIAS_FP32
    scale_e8m0_unbiased = tl.maximum(scale_e8m0_unbiased, -127)
    scale_e8m0_unbiased = tl.minimum(scale_e8m0_unbiased, 127)
    bs_e8m0 = (scale_e8m0_unbiased + 127).to(tl.uint8)
    quant_scale = tl.exp2(-scale_e8m0_unbiased.to(tl.float32))
    
    qx_scaled = qx * quant_scale
    qx_uint = qx_scaled.to(tl.uint32, bitcast=True)
    sign = qx_uint & SIGN_MASK
    qx_uint = qx_uint ^ sign
    qx_fp32 = qx_uint.to(tl.float32, bitcast=True)
    
    is_saturate = qx_fp32 >= 6.0
    is_denormal = qx_fp32 < 1.0
    
    DENORM_EXP: tl.constexpr = (EXP_BIAS_FP32 - EXP_BIAS_FP4) + (MBITS_F32 - MBITS_FP4) + 1
    DENORM_MAGIC: tl.constexpr = DENORM_EXP << MBITS_F32
    DENORM_MAGIC_FLOAT: tl.constexpr = tl.cast(DENORM_MAGIC, tl.float32, bitcast=True)
    denormal_x = (qx_fp32 + DENORM_MAGIC_FLOAT).to(tl.uint32, bitcast=True) - DENORM_MAGIC
    denormal_x = denormal_x.to(tl.uint8)
    
    mant_odd = (qx_uint >> (MBITS_F32 - MBITS_FP4)) & 1
    val_to_add = ((EXP_BIAS_FP4 - EXP_BIAS_FP32) << MBITS_F32) + (1 << 21) - 1
    normal_x = qx_uint + val_to_add
    normal_x = normal_x + mant_odd
    normal_x = (normal_x >> (MBITS_F32 - MBITS_FP4)).to(tl.uint8)
    
    e2m1_value = tl.full(qx_uint.type.get_block_shapes(), 0x7, dtype=tl.uint8)
    e2m1_value = tl.where(~is_saturate, normal_x, e2m1_value)
    e2m1_value = tl.where(is_denormal, denormal_x, e2m1_value)
    
    SIGN_SHIFT: tl.constexpr = MBITS_F32 + EBITS_F32 - MBITS_FP4 - EBITS_FP4
    sign_fp4 = (sign >> SIGN_SHIFT).to(tl.uint8)
    e2m1_value = e2m1_value | sign_fp4
    
    e2m1_value = e2m1_value.reshape(BLOCK_SIZE_M, NUM_QUANT_BLOCKS, MXFP4_QUANT_BLOCK_SIZE // 2, 2)
    evens, odds = tl.split(e2m1_value)
    x_fp4 = evens | (odds << 4)
    x_fp4 = x_fp4.reshape(BLOCK_SIZE_M, BLOCK_SIZE_N // 2)
    
    # Store outputs
    fp4_offs_n = tl.arange(0, BLOCK_SIZE_N // 2)
    fp4_offs = m_offs[:, None] * stride_out_fp4_m + fp4_offs_n[None, :] * stride_out_fp4_n
    fp4_mask = mask_m[:, None] & (fp4_offs_n < (n_cols // 2))[None, :]
    tl.store(out_fp4_ptr + fp4_offs, x_fp4, mask=fp4_mask, cache_modifier=".cs")
    
    bs_e8m0_flat = bs_e8m0.reshape(BLOCK_SIZE_M, NUM_QUANT_BLOCKS)
    scale_offs_n = tl.arange(0, NUM_QUANT_BLOCKS)
    scale_offs = m_offs[:, None] * stride_out_scale_m + scale_offs_n[None, :] * stride_out_scale_n
    num_scale_cols = (n_cols + MXFP4_QUANT_BLOCK_SIZE - 1) // MXFP4_QUANT_BLOCK_SIZE
    scale_mask = mask_m[:, None] & (scale_offs_n < num_scale_cols)[None, :]
    tl.store(out_scale_ptr + scale_offs, bs_e8m0_flat, mask=scale_mask, cache_modifier=".cs")
