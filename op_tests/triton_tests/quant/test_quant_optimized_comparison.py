# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2025, Advanced Micro Devices, Inc. All rights reserved.

"""
Test file comparing original and optimized quantization kernels.
Verifies that optimized kernels produce outputs matching original within 1e-2 tolerance.
"""

import torch
import pytest
import time

from aiter.ops.triton.quant import (
    static_per_tensor_quant_fp8_i8,
    dynamic_per_tensor_quant_fp8_i8,
    dynamic_per_token_quant_fp8_i8,
    dynamic_mxfp4_quant,
)
from aiter.ops.triton.quant_optimized import (
    static_per_tensor_quant_fp8_i8_optimized,
    dynamic_per_tensor_quant_fp8_i8_optimized,
    dynamic_per_token_quant_fp8_i8_optimized,
    dynamic_mxfp4_quant_optimized,
)
from aiter.ops.triton.utils.types import get_fp8_e4m3_dtype

# Tolerance for comparing original vs optimized
ATOL = 1e-2
RTOL = 1e-2


class TestStaticPerTensorQuantComparison:
    """Compare original and optimized static per-tensor quantization."""

    @pytest.mark.parametrize(
        "M, N",
        [
            (1, 32),
            (32, 32),
            (2, 16),
            (10, 128),
            (32, 8192),
            (1024, 128),
            (2048, 1024),
            (193, 75),
            (4096, 4096),
            (128, 7168),
            (256, 14336),
        ],
    )
    @pytest.mark.parametrize("dtype_in", [torch.float16, torch.bfloat16, torch.float32])
    @pytest.mark.parametrize("dtype_quant", [torch.int8, get_fp8_e4m3_dtype()])
    def test_static_per_tensor_quant_matches(self, M: int, N: int, dtype_in, dtype_quant):
        """Verify optimized kernel produces same output as original."""
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=dtype_in, device="cuda")
        scale = torch.randn(1, dtype=torch.float32, device="cuda").abs() + 0.01

        # Original
        original_out = torch.empty_like(x, dtype=dtype_quant, device="cuda")
        original_out = static_per_tensor_quant_fp8_i8(original_out, x, scale)

        # Optimized
        optimized_out = torch.empty_like(x, dtype=dtype_quant, device="cuda")
        optimized_out = static_per_tensor_quant_fp8_i8_optimized(optimized_out, x, scale)

        # Compare
        torch.testing.assert_close(
            optimized_out.to(dtype=torch.float32),
            original_out.to(dtype=torch.float32),
            atol=ATOL,
            rtol=RTOL,
        )


class TestDynamicPerTensorQuantComparison:
    """Compare original and optimized dynamic per-tensor quantization."""

    @pytest.mark.parametrize(
        "M, N",
        [
            (1, 32),
            (32, 32),
            (2, 16),
            (10, 128),
            (32, 8192),
            (93, 75),
            (1024, 1024),
            (2048, 2048),
            (128, 7168),
        ],
    )
    @pytest.mark.parametrize("dtype_in", [torch.float16, torch.bfloat16, torch.float32])
    @pytest.mark.parametrize("dtype_quant", [torch.int8, get_fp8_e4m3_dtype()])
    def test_dynamic_per_tensor_quant_matches(self, M: int, N: int, dtype_in, dtype_quant):
        """Verify optimized kernel produces same output as original."""
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=dtype_in, device="cuda")

        # Original
        original_out = torch.empty_like(x, dtype=dtype_quant, device="cuda")
        original_scale = torch.zeros(1, dtype=torch.float32, device="cuda")
        original_out, original_scale = dynamic_per_tensor_quant_fp8_i8(
            original_out, x, original_scale
        )

        # Optimized
        optimized_out = torch.empty_like(x, dtype=dtype_quant, device="cuda")
        optimized_scale = torch.zeros(1, dtype=torch.float32, device="cuda")
        optimized_out, optimized_scale = dynamic_per_tensor_quant_fp8_i8_optimized(
            optimized_out, x, optimized_scale
        )

        # Compare scale
        torch.testing.assert_close(
            optimized_scale,
            original_scale,
            atol=ATOL,
            rtol=RTOL,
        )

        # Compare output
        torch.testing.assert_close(
            optimized_out.to(dtype=torch.float32),
            original_out.to(dtype=torch.float32),
            atol=ATOL,
            rtol=RTOL,
        )


class TestDynamicPerTokenQuantComparison:
    """Compare original and optimized dynamic per-token quantization."""

    @pytest.mark.parametrize(
        "M, N",
        [
            (256, 13),
            (2, 16),
            (1, 32),
            (32, 32),
            (192, 96),
            (1024, 128),
            (48, 96),
            (400, 400),
            (32, 4096),
            (128, 7168),
            (256, 14336),
        ],
    )
    @pytest.mark.parametrize("dtype_in", [torch.float16, torch.bfloat16, torch.float32])
    @pytest.mark.parametrize("dtype_quant", [torch.int8, get_fp8_e4m3_dtype()])
    def test_dynamic_per_token_quant_matches(self, M: int, N: int, dtype_in, dtype_quant):
        """Verify optimized kernel produces same output as original."""
        torch.manual_seed(42)
        x = torch.rand((M, N), dtype=dtype_in, device="cuda")

        # Original
        original_out = torch.empty_like(x, dtype=dtype_quant, device="cuda")
        original_scale = torch.zeros(M, dtype=torch.float32, device="cuda")
        original_out, original_scale = dynamic_per_token_quant_fp8_i8(
            original_out, x, original_scale
        )

        # Optimized
        optimized_out = torch.empty_like(x, dtype=dtype_quant, device="cuda")
        optimized_scale = torch.zeros(M, dtype=torch.float32, device="cuda")
        optimized_out, optimized_scale = dynamic_per_token_quant_fp8_i8_optimized(
            optimized_out, x, optimized_scale
        )

        # Compare scale
        torch.testing.assert_close(
            optimized_scale,
            original_scale,
            atol=ATOL,
            rtol=RTOL,
        )

        # Compare output
        torch.testing.assert_close(
            optimized_out.to(dtype=torch.float32),
            original_out.to(dtype=torch.float32),
            atol=ATOL,
            rtol=RTOL,
        )


class TestDynamicMXFP4QuantComparison:
    """Compare original and optimized dynamic MXFP4 quantization."""

    @pytest.mark.parametrize(
        "M, N",
        [
            (1, 4),
            (1, 28),
            (1, 32),
            (1, 64),
            (1, 68),
            (2, 4),
            (2, 28),
            (2, 32),
            (2, 64),
            (2, 68),
            (128, 4),
            (128, 28),
            (128, 32),
            (128, 64),
            (128, 68),
            (256, 32),
            (160, 40),
            (280, 20),
            (512, 512),
            (1024, 1024),
        ],
    )
    @pytest.mark.parametrize("dtype", [torch.bfloat16])
    def test_dynamic_mxfp4_quant_matches(self, M: int, N: int, dtype):
        """Verify optimized kernel produces same output as original."""
        torch.cuda.empty_cache()
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=dtype, device="cuda")

        # Original
        original_out, original_scale = dynamic_mxfp4_quant(x)

        # Optimized
        optimized_out, optimized_scale = dynamic_mxfp4_quant_optimized(x)

        # Compare scale
        torch.testing.assert_close(optimized_scale, original_scale)

        # Compare output
        torch.testing.assert_close(optimized_out, original_out)


class TestPerformanceComparison:
    """Performance comparison between original and optimized kernels."""

    def _benchmark(self, fn, *args, warmup=5, iters=20):
        """Simple benchmark function."""
        for _ in range(warmup):
            fn(*args)
        torch.cuda.synchronize()
        
        start = torch.cuda.Event(enable_timing=True)
        end = torch.cuda.Event(enable_timing=True)
        
        start.record()
        for _ in range(iters):
            fn(*args)
        end.record()
        torch.cuda.synchronize()
        
        return start.elapsed_time(end) / iters * 1000  # us

    @pytest.mark.parametrize(
        "M, N",
        [
            (1024, 1024),
            (2048, 2048),
            (4096, 4096),
            (128, 7168),
            (256, 14336),
        ],
    )
    def test_static_per_tensor_quant_speedup(self, M: int, N: int):
        """Measure speedup of optimized static per-tensor quant."""
        torch.manual_seed(42)
        fp8_dtype = get_fp8_e4m3_dtype()
        x = torch.randn((M, N), dtype=torch.bfloat16, device="cuda")
        scale = torch.randn(1, dtype=torch.float32, device="cuda").abs() + 0.01
        
        # Original
        def run_original():
            out = torch.empty_like(x, dtype=fp8_dtype, device="cuda")
            return static_per_tensor_quant_fp8_i8(out, x, scale)
        
        # Optimized
        def run_optimized():
            out = torch.empty_like(x, dtype=fp8_dtype, device="cuda")
            return static_per_tensor_quant_fp8_i8_optimized(out, x, scale)
        
        orig_time = self._benchmark(run_original)
        opt_time = self._benchmark(run_optimized)
        speedup = orig_time / opt_time
        
        print(f"\nstatic_per_tensor_quant ({M}x{N}): original={orig_time:.2f}us, optimized={opt_time:.2f}us, speedup={speedup:.2f}x")

    @pytest.mark.parametrize(
        "M, N",
        [
            (1024, 1024),
            (2048, 2048),
            (4096, 4096),
            (128, 7168),
            (256, 14336),
        ],
    )
    def test_dynamic_per_token_quant_speedup(self, M: int, N: int):
        """Measure speedup of optimized dynamic per-token quant."""
        torch.manual_seed(42)
        fp8_dtype = get_fp8_e4m3_dtype()
        x = torch.randn((M, N), dtype=torch.bfloat16, device="cuda")
        
        # Original
        def run_original():
            out = torch.empty_like(x, dtype=fp8_dtype, device="cuda")
            scale = torch.zeros(M, dtype=torch.float32, device="cuda")
            return dynamic_per_token_quant_fp8_i8(out, x, scale)
        
        # Optimized
        def run_optimized():
            out = torch.empty_like(x, dtype=fp8_dtype, device="cuda")
            scale = torch.zeros(M, dtype=torch.float32, device="cuda")
            return dynamic_per_token_quant_fp8_i8_optimized(out, x, scale)
        
        orig_time = self._benchmark(run_original)
        opt_time = self._benchmark(run_optimized)
        speedup = orig_time / opt_time
        
        print(f"\ndynamic_per_token_quant ({M}x{N}): original={orig_time:.2f}us, optimized={opt_time:.2f}us, speedup={speedup:.2f}x")

    @pytest.mark.parametrize(
        "M, N",
        [
            (256, 256),
            (512, 512),
            (1024, 1024),
            (2048, 2048),
        ],
    )
    def test_dynamic_mxfp4_quant_speedup(self, M: int, N: int):
        """Measure speedup of optimized dynamic MXFP4 quant."""
        torch.manual_seed(42)
        x = torch.randn((M, N), dtype=torch.bfloat16, device="cuda")
        
        orig_time = self._benchmark(dynamic_mxfp4_quant, x)
        opt_time = self._benchmark(dynamic_mxfp4_quant_optimized, x)
        speedup = orig_time / opt_time
        
        print(f"\ndynamic_mxfp4_quant ({M}x{N}): original={orig_time:.2f}us, optimized={opt_time:.2f}us, speedup={speedup:.2f}x")


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])


