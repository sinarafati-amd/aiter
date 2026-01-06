# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.
"""
Unit tests for quant_moe.py quantization kernels.
Tests downcast_to_static_fp8, downcast_to_mxfp, and upcast_from_mxfp functions.
"""

import torch
import pytest
import triton

from aiter.ops.triton.quant_moe import (
    downcast_to_static_fp8,
    downcast_to_static_fp8_3d,
    downcast_to_mxfp,
    upcast_from_mxfp,
    DequantScaleRoundingMode,
)

DEBUG = False


def reference_downcast_to_static_fp8(x: torch.Tensor, scale: torch.Tensor) -> torch.Tensor:
    """Reference implementation for static FP8 quantization."""
    x_f32 = x.to(torch.float32)
    scaled = x_f32 / scale.item()
    # Clamp to FP8 range
    fp8_max = torch.finfo(torch.float8_e4m3fn).max
    scaled = torch.clamp(scaled, -fp8_max, fp8_max)
    return scaled.to(torch.float8_e4m3fn)


def reference_downcast_to_mxfp(
    src_tensor: torch.Tensor,
    out_quant_type: torch.dtype,
    axis: int,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Reference implementation for MXFP quantization."""
    ndim = src_tensor.ndim
    axis = axis if axis >= 0 else axis + ndim
    
    # Move axis to last dimension
    src_tensor = src_tensor.transpose(axis, ndim - 1)
    
    is_fp4 = out_quant_type == torch.uint8
    divisor = 2 if is_fp4 else 1
    L = src_tensor.shape[-1]
    
    # Reshape to 2D for processing
    flat_shape = (-1, L)
    flat_tensor = src_tensor.reshape(flat_shape).to(torch.float32)
    
    # Calculate scales for each group of 32 elements
    num_groups = triton.cdiv(L, 32)
    M = flat_tensor.shape[0]
    
    out_quant_tensor = torch.zeros((M, L // divisor), dtype=out_quant_type, device=src_tensor.device)
    out_scale = torch.zeros((M, num_groups), dtype=torch.uint8, device=src_tensor.device)
    
    for i in range(num_groups):
        start_idx = i * 32
        end_idx = min(start_idx + 32, L)
        group = flat_tensor[:, start_idx:end_idx]
        
        # Calculate scale (power of 2 that covers the max value)
        abs_max = torch.max(torch.abs(group), dim=1, keepdim=True).values
        
        if out_quant_type == torch.uint8:  # FP4
            max_quant_val = 6.0
        elif out_quant_type == torch.float8_e4m3fn:
            max_quant_val = 448.0
        else:  # float8_e5m2
            max_quant_val = 57344.0
        
        dequant_scale = abs_max / max_quant_val
        
        # Round to power of 2 (ROUND_UP)
        dequant_scale_u32 = dequant_scale.view(torch.int32)
        dequant_scale_u32 = (dequant_scale_u32 + 0x007FFFFF) & 0x7F800000
        dequant_scale_rounded = dequant_scale_u32.view(torch.float32)
        
        # Compute quant scale (inverse)
        quant_scale = torch.where(dequant_scale_rounded == 0, 
                                   torch.zeros_like(dequant_scale_rounded),
                                   1.0 / dequant_scale_rounded)
        
        # Quantize the group
        scaled_group = group * quant_scale
        
        # Extract exponent for scale storage
        exponent = (dequant_scale_u32.squeeze(-1) >> 23).to(torch.uint8)
        out_scale[:, i] = exponent
        
        if not is_fp4:
            # Store as FP8
            scaled_group = torch.clamp(scaled_group, -max_quant_val, max_quant_val)
            out_quant_tensor[:, start_idx:end_idx] = scaled_group.to(out_quant_type)
    
    # Reshape back
    out_shape = src_tensor.shape[:-1] + (L // divisor,)
    out_scale_shape = src_tensor.shape[:-1] + (num_groups,)
    
    out_quant_tensor = out_quant_tensor.reshape(out_shape)
    out_scale = out_scale.reshape(out_scale_shape)
    
    # Transpose back
    out_quant_tensor = out_quant_tensor.transpose(axis, ndim - 1)
    out_scale = out_scale.transpose(axis, ndim - 1)
    
    return out_quant_tensor, out_scale


class TestDowncastToStaticFP8:
    """Tests for downcast_to_static_fp8 function."""
    
    @pytest.mark.parametrize("M, N", [
        (1, 32),
        (32, 32),
        (16, 64),
        (64, 128),
        (128, 256),
        (256, 512),
        (512, 1024),
        (1024, 2048),
        (2048, 4096),
        # Non-power-of-2 sizes
        (17, 33),
        (65, 129),
        (100, 200),
    ])
    @pytest.mark.parametrize("dtype", [torch.float16, torch.bfloat16])
    def test_downcast_fp8_correctness(self, M: int, N: int, dtype):
        """Test correctness of static FP8 downcast."""
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=dtype, device="cuda")
        scale = torch.tensor([0.5], dtype=torch.float32, device="cuda")
        
        # Run Triton kernel
        result = downcast_to_static_fp8(x, scale)
        
        # Run reference
        expected = reference_downcast_to_static_fp8(x, scale)
        
        if DEBUG:
            print(f"Result: {result[:2, :5]}")
            print(f"Expected: {expected[:2, :5]}")
        
        # Compare (convert to float32 for comparison)
        torch.testing.assert_close(
            result.to(torch.float32),
            expected.to(torch.float32),
            atol=1e-2,
            rtol=1e-2,
        )
    
    @pytest.mark.parametrize("E, M, N", [
        (2, 16, 32),
        (4, 32, 64),
        (8, 64, 128),
        (16, 128, 256),
    ])
    @pytest.mark.parametrize("dtype", [torch.float16, torch.bfloat16])
    def test_downcast_fp8_3d_correctness(self, E: int, M: int, N: int, dtype):
        """Test correctness of 3D static FP8 downcast."""
        torch.manual_seed(42)
        x = torch.randn((E, M, N), dtype=dtype, device="cuda")
        scale = torch.tensor([0.25], dtype=torch.float32, device="cuda")
        
        result = downcast_to_static_fp8_3d(x, scale)
        
        # Reference: reshape to 2D, process, reshape back
        x2d = x.reshape(E * M, N)
        expected_2d = reference_downcast_to_static_fp8(x2d, scale)
        expected = expected_2d.reshape(E, M, N)
        
        torch.testing.assert_close(
            result.to(torch.float32),
            expected.to(torch.float32),
            atol=1e-2,
            rtol=1e-2,
        )


class TestDowncastToMXFP:
    """Tests for downcast_to_mxfp function."""
    
    @pytest.mark.parametrize("shape", [
        (32, 64),
        (64, 128),
        (128, 256),
        (256, 512),
    ])
    @pytest.mark.parametrize("out_dtype", [torch.float8_e4m3fn, torch.float8_e5m2])
    @pytest.mark.parametrize("axis", [-1, 0])
    def test_downcast_mxfp8_shape(self, shape, out_dtype, axis):
        """Test output shape of MXFP8 downcast."""
        torch.manual_seed(42)
        x = torch.randn(shape, dtype=torch.bfloat16, device="cuda")
        
        quant_tensor, scale = downcast_to_mxfp(x, out_dtype, axis)
        
        # Check shapes
        expected_quant_shape = x.shape
        axis_normalized = axis if axis >= 0 else axis + x.ndim
        expected_scale_shape = list(x.shape)
        expected_scale_shape[axis_normalized] = triton.cdiv(x.shape[axis_normalized], 32)
        
        assert quant_tensor.shape == expected_quant_shape, \
            f"Quant tensor shape mismatch: {quant_tensor.shape} vs {expected_quant_shape}"
        assert quant_tensor.dtype == out_dtype
        assert scale.dtype == torch.uint8
    
    @pytest.mark.parametrize("shape", [
        (32, 64),
        (64, 128),
    ])
    @pytest.mark.parametrize("out_dtype", [torch.uint8])  # FP4
    @pytest.mark.parametrize("axis", [-1])
    def test_downcast_mxfp4_shape(self, shape, out_dtype, axis):
        """Test output shape of MXFP4 downcast."""
        torch.manual_seed(42)
        x = torch.randn(shape, dtype=torch.bfloat16, device="cuda")
        
        quant_tensor, scale = downcast_to_mxfp(x, out_dtype, axis)
        
        # For FP4, the output is packed (2 values per byte)
        axis_normalized = axis if axis >= 0 else axis + x.ndim
        expected_quant_shape = list(x.shape)
        expected_quant_shape[axis_normalized] = x.shape[axis_normalized] // 2
        
        assert quant_tensor.shape == tuple(expected_quant_shape)
        assert quant_tensor.dtype == torch.uint8


class TestUpcastFromMXFP:
    """Tests for upcast_from_mxfp function."""
    
    @pytest.mark.parametrize("shape", [
        (32, 64),
        (64, 128),
        (128, 256),
    ])
    @pytest.mark.parametrize("quant_dtype", [torch.float8_e4m3fn, torch.float8_e5m2])
    @pytest.mark.parametrize("out_dtype", [torch.float16, torch.bfloat16])
    @pytest.mark.parametrize("axis", [-1])
    def test_upcast_mxfp8_roundtrip(self, shape, quant_dtype, out_dtype, axis):
        """Test roundtrip (downcast then upcast) for MXFP8."""
        torch.manual_seed(42)
        x = torch.randn(shape, dtype=out_dtype, device="cuda")
        # Use smaller values to avoid overflow
        x = x * 0.1
        
        # Downcast
        quant_tensor, scale = downcast_to_mxfp(x, quant_dtype, axis)
        
        # Upcast
        result = upcast_from_mxfp(quant_tensor, scale, out_dtype, axis)
        
        assert result.shape == x.shape
        assert result.dtype == out_dtype
        
        # Check roundtrip error is reasonable (quantization introduces error)
        error = torch.abs(result - x)
        max_error = error.max().item()
        mean_error = error.mean().item()
        
        if DEBUG:
            print(f"Max error: {max_error}, Mean error: {mean_error}")
        
        # For MXFP8, expect relatively small error
        assert mean_error < 0.1, f"Mean error too high: {mean_error}"
    
    @pytest.mark.parametrize("shape", [
        (32, 64),
        (64, 128),
    ])
    @pytest.mark.parametrize("out_dtype", [torch.float16, torch.bfloat16])
    def test_upcast_mxfp4_roundtrip(self, shape, out_dtype):
        """Test roundtrip for MXFP4."""
        torch.manual_seed(42)
        x = torch.randn(shape, dtype=out_dtype, device="cuda")
        x = x * 0.5  # Scale down to avoid saturation
        
        # Downcast to FP4
        quant_tensor, scale = downcast_to_mxfp(x, torch.uint8, axis=-1)
        
        # Upcast
        result = upcast_from_mxfp(quant_tensor, scale, out_dtype, axis=-1)
        
        assert result.shape == x.shape
        assert result.dtype == out_dtype
        
        # FP4 has larger quantization error
        error = torch.abs(result - x)
        mean_error = error.mean().item()
        
        if DEBUG:
            print(f"FP4 Mean error: {mean_error}")
        
        # Allow larger error for FP4
        assert mean_error < 0.5, f"Mean error too high: {mean_error}"


class TestDequantScaleRoundingMode:
    """Test different rounding modes for quantization scale."""
    
    @pytest.mark.parametrize("rounding_mode", [
        DequantScaleRoundingMode.ROUND_UP,
        DequantScaleRoundingMode.ROUND_DOWN,
    ])
    def test_rounding_modes(self, rounding_mode):
        """Test that different rounding modes work."""
        torch.manual_seed(42)
        x = torch.randn((64, 128), dtype=torch.bfloat16, device="cuda")
        
        quant_tensor, scale = downcast_to_mxfp(
            x, torch.float8_e4m3fn, axis=-1,
            DEQUANT_SCALE_ROUNDING_MODE=rounding_mode
        )
        
        assert quant_tensor.shape == x.shape
        assert scale.dtype == torch.uint8


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-x"])


