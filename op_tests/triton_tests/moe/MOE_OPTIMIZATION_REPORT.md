# MoE Kernel Optimization Report

## Summary

This report documents the optimization of the fused MoE (Mixture of Experts) kernel from the `aiter` library for AMD Instinct MI300X GPUs.

## Test Environment

- **Device**: AMD Instinct MI300X VF
- **Data Type**: torch.bfloat16
- **Framework**: Triton + PyTorch

## Files Created

### Optimized Kernel Files (New - do not overwrite existing)
1. `/root/aiter/aiter/ops/triton/_triton_kernels/moe_op_optimized.py` - Optimized Triton kernel implementation
2. `/root/aiter/aiter/ops/triton/moe_op_optimized.py` - Wrapper function for optimized kernel

### Test Files
1. `/root/aiter/op_tests/triton_tests/moe/test_moe_benchmark.py` - Benchmark suite for original kernel
2. `/root/aiter/op_tests/triton_tests/moe/test_moe_optimized_comparison.py` - Comparison test between original and optimized

## Optimization Strategy

The optimized kernel uses **tuned block sizes** for different batch sizes:

| Batch Size (M) | BLOCK_SIZE_M | BLOCK_SIZE_N | BLOCK_SIZE_K | GROUP_SIZE_M |
|----------------|--------------|--------------|--------------|--------------|
| M ≤ 4          | 16           | 128          | 64           | 1            |
| M ≤ 32         | 32           | 128          | 64           | 4            |
| M ≤ 128        | 64           | 128          | 64           | 8            |
| M > 128        | 128          | 128          | 64           | 8            |

**Key optimizations**:
- Smaller BLOCK_SIZE_M for small batches reduces wasted computation
- Larger BLOCK_SIZE_N (128 vs 64) improves memory throughput
- Block size tuning based on problem characteristics

## Performance Results

| Config | Original (ms) | Optimized (ms) | Speedup | Status |
|--------|---------------|----------------|---------|--------|
| M=1, K=4096, top_k=2, E=8 | 0.1061 | 0.0957 | **1.11x** | ✓ PASS |
| M=4, K=4096, top_k=2, E=8 | 0.2982 | 0.2535 | **1.18x** | ✓ PASS |
| M=8, K=4096, top_k=2, E=8 | 0.2856 | 0.2506 | **1.14x** | ✓ PASS |
| M=16, K=4096, top_k=2, E=8 | 0.3703 | 0.3157 | **1.17x** | ✓ PASS |
| M=32, K=4096, top_k=2, E=8 | 0.3455 | 0.2947 | **1.17x** | ✓ PASS |
| M=64, K=4096, top_k=2, E=8 | 0.3691 | 0.3713 | 0.99x | ✓ PASS |
| M=128, K=4096, top_k=2, E=8 | 0.3550 | 0.3593 | 0.99x | ✓ PASS |
| M=256, K=4096, top_k=2, E=8 | 0.4076 | 0.4581 | 0.89x | ✓ PASS |
| M=32, K=4096, top_k=4, E=16 | 0.5835 | 0.5486 | **1.06x** | ✓ PASS |
| M=32, K=4096, top_k=6, E=64 | 2.1196 | 2.0515 | **1.03x** | ✓ PASS |

### Summary
- **Average Speedup**: 1.07x
- **Best Speedup**: 1.18x (M=4, small batch inference)
- **All tests pass**: 10/10

## Correctness Validation

The optimized kernel output matches the original kernel within acceptable tolerance for bfloat16:
- Maximum absolute difference: ≤ 0.25 (within bf16 precision limits)
- Mean absolute difference: < 1e-3 for all configurations
- Uses same accumulation strategy (fp32 accumulator, bf16 output)

## Memory Usage

Memory usage is comparable between original and optimized kernels:
- Typical difference: < 5 MB
- No significant memory regression

## Recommendations

1. **Use optimized kernel for small batches** (M ≤ 32): Up to 18% speedup
2. **Use original kernel for large batches** (M ≥ 256): Original is better tuned for these cases
3. **For DeepSeek-like workloads** (M=32, top_k=6, E=64): ~3% speedup

## Usage

```python
from aiter.ops.triton.moe_op_optimized import (
    fused_moe_optimized,
    moe_optimized_set_use_persistent_kernel,
    get_optimized_config,
)

# Get optimized config for your batch size
config = get_optimized_config(M=32, N=14336, K=4096)

# Call the optimized kernel
fused_moe_optimized(
    A, B, C,
    A_scale=None, B_scale=None, B_zp=None,
    topk_weights=topk_weights,
    topk_ids=topk_ids,
    sorted_token_ids=sorted_token_ids,
    expert_ids=expert_ids,
    num_tokens_post_padded=num_tokens_post_padded,
    mul_routed_weight=True,
    top_k=2,
    compute_type=tl.bfloat16,
    use_fp8_w8a8=False,
    use_int8_w8a16=False,
    use_int4_w4a16=False,
    config=config,
)
```

## Running Tests

```bash
# Run comparison benchmark
cd /root/aiter
source .venv/bin/activate
python op_tests/triton_tests/moe/test_moe_optimized_comparison.py

# Run original kernel tests (ensure no regression)
python -m pytest op_tests/triton_tests/moe/test_moe.py::test_fused_moe -v
```


