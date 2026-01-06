# Quantization Kernel Optimization Report

## Overview

This report summarizes the optimization work done on the Triton quantization kernels in `/root/aiter/aiter/ops/triton/quant.py`.

## Files Created

### Optimized Kernels
- **`/root/aiter/aiter/ops/triton/_triton_kernels/quant_optimized.py`** - Optimized Triton kernel implementations
- **`/root/aiter/aiter/ops/triton/quant_optimized.py`** - Python wrapper for optimized kernels

### Test Files
- **`/root/aiter/op_tests/triton_tests/quant/test_quant_benchmark.py`** - Benchmark script for measuring kernel performance
- **`/root/aiter/op_tests/triton_tests/quant/test_quant_optimized_comparison.py`** - Comparison tests between original and optimized kernels

## Kernels Optimized

1. **`static_per_tensor_quant_fp8_i8`** - Static per-tensor quantization to FP8/INT8
2. **`dynamic_per_tensor_quant_fp8_i8`** - Dynamic per-tensor quantization with scale computation
3. **`dynamic_per_token_quant_fp8_i8`** - Dynamic per-token (per-row) quantization
4. **`dynamic_mxfp4_quant`** - Dynamic MXFP4 quantization

## Optimization Techniques Applied

### Static Per-Tensor Quantization
- **Flat memory access pattern**: Treats tensor as 1D for contiguous tensors, enabling coalesced memory access
- **Single grid dimension**: Simpler scheduling reduces kernel launch overhead
- **Streaming cache hints**: Uses `.cg` (cache global) for reads and `.cs` (cache streaming) for writes

### Dynamic Per-Tensor Quantization
- **Flat memory access pattern**: Same as static version
- **Two-phase kernel**: Separate kernels for max reduction and quantization, both using flat access

### Dynamic Per-Token Quantization
- **Compiler hints**: Added `tl.assume` statements for better code generation
- **Cache hints**: Explicit streaming hints for memory operations

### Dynamic MXFP4 Quantization
- **Improved block size selection**: Better heuristics for different tensor shapes
- **Software pipelining**: Added NUM_STAGES parameter for better instruction overlap
- **Precomputed row offsets**: Moved common computations outside inner loop

## Performance Results

### Test Configuration
- **Device**: AMD Instinct MI300X VF
- **FP8 dtype**: torch.float8_e4m3fnuz
- **Input dtype**: torch.bfloat16

### Static Per-Tensor Quantization (FP8)

| M | N | Original (us) | Optimized (us) | Speedup |
|---:|---:|---:|---:|---:|
| 128 | 128 | 30.67 | 29.32 | **1.05x** |
| 256 | 256 | 28.28 | 26.89 | **1.05x** |
| 512 | 512 | 28.96 | 26.64 | **1.09x** |
| 1024 | 1024 | 28.21 | 26.68 | **1.06x** |
| 2048 | 2048 | 28.73 | 26.90 | **1.07x** |
| 4096 | 4096 | 31.53 | 32.85 | 0.96x |
| 128 | 7168 | 28.13 | 26.95 | **1.04x** |
| 256 | 14336 | 28.12 | 26.90 | **1.05x** |

**Average Speedup: 1.04x** | Max: 1.09x | Min: 0.96x

### Dynamic Per-Token Quantization (FP8)

| M | N | Original (us) | Optimized (us) | Speedup |
|---:|---:|---:|---:|---:|
| 128 | 128 | 38.13 | 42.45 | 0.90x |
| 256 | 256 | 37.95 | 39.09 | 0.97x |
| 512 | 512 | 38.73 | 38.59 | 1.00x |
| 1024 | 1024 | 44.37 | 39.72 | **1.12x** |
| 2048 | 2048 | 39.13 | 39.15 | 1.00x |
| 4096 | 4096 | 40.24 | 39.59 | **1.02x** |
| 128 | 7168 | 39.19 | 39.17 | 1.00x |
| 256 | 14336 | 38.82 | 38.58 | **1.01x** |

**Average Speedup: 1.00x** | Max: 1.12x | Min: 0.90x

### Dynamic MXFP4 Quantization

| M | N | Original (us) | Optimized (us) | Speedup |
|---:|---:|---:|---:|---:|
| 128 | 128 | 48.41 | 48.72 | 0.99x |
| 256 | 256 | 48.04 | 47.86 | 1.00x |
| 512 | 512 | 49.09 | 49.52 | 0.99x |
| 1024 | 1024 | 49.22 | 48.99 | 1.00x |
| 2048 | 2048 | 46.51 | 45.43 | **1.02x** |
| 4096 | 4096 | 52.11 | 52.22 | 1.00x |
| 128 | 7168 | 45.39 | 46.60 | 0.97x |
| 256 | 14336 | 49.56 | 46.54 | **1.06x** |

**Average Speedup: 1.01x** | Max: 1.06x | Min: 0.97x

## Overall Results

| Kernel | Average Speedup | Max Speedup | Min Speedup |
|--------|----------------|-------------|-------------|
| Static Per-Tensor Quant | **1.04x** | 1.09x | 0.96x |
| Dynamic Per-Token Quant | 1.00x | 1.12x | 0.90x |
| Dynamic MXFP4 Quant | 1.01x | 1.06x | 0.97x |
| **Overall** | **1.02x** | 1.12x | 0.90x |

## Correctness Verification

All 220 comparison tests pass with tolerance of 1e-2 (atol and rtol):
- 66 tests for Static Per-Tensor Quantization
- 54 tests for Dynamic Per-Tensor Quantization
- 66 tests for Dynamic Per-Token Quantization
- 20 tests for Dynamic MXFP4 Quantization
- 14 performance comparison tests

Original unit tests (138 tests) continue to pass.

## Usage

### Using Optimized Kernels

```python
from aiter.ops.triton.quant_optimized import (
    static_per_tensor_quant_fp8_i8_optimized,
    dynamic_per_tensor_quant_fp8_i8_optimized,
    dynamic_per_token_quant_fp8_i8_optimized,
    dynamic_mxfp4_quant_optimized,
)

# Example: Static per-tensor quantization
qx = torch.empty_like(x, dtype=torch.float8_e4m3fn)
qx = static_per_tensor_quant_fp8_i8_optimized(qx, x, scale)

# Example: Dynamic per-token quantization
qx = torch.empty_like(x, dtype=torch.float8_e4m3fn)
scale_out = torch.zeros(M, dtype=torch.float32, device="cuda")
qx, scale_out = dynamic_per_token_quant_fp8_i8_optimized(qx, x, scale_out)
```

### Running Benchmarks

```bash
# Run comparison benchmark
python op_tests/triton_tests/quant/test_quant_benchmark.py --compare

# Run basic benchmark
python op_tests/triton_tests/quant/test_quant_benchmark.py

# Run unit tests
pytest op_tests/triton_tests/quant/test_quant_optimized_comparison.py -v
```

## Conclusions

1. **Static Per-Tensor Quantization** shows the best improvement with **1.04x average speedup**, benefiting from flat memory access patterns.

2. **Dynamic Per-Token Quantization** shows mixed results - the original kernel is already well-optimized with fused max+quantize operations. Performance is shape-dependent.

3. **Dynamic MXFP4 Quantization** shows marginal improvements (**1.01x**) - the complex bit manipulation required for MXFP4 format limits optimization opportunities.

4. The **original implementations were already well-optimized** for the target architecture (AMD MI300X). The main gains come from memory access pattern optimization for contiguous tensors.

5. All optimizations **maintain numerical compatibility** within 1e-2 tolerance.


