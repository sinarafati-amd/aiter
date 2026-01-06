# E2E MoE Kernel Optimization Report

## Summary

This report documents the optimization work done on the `e2e_moe` kernel located at `/root/aiter/aiter/ops/triton/moe_op_e2e.py`.

### Key Results

| Batch Size | Original (ms) | Optimized (ms) | Speedup | Correctness |
|------------|---------------|----------------|---------|-------------|
| M=16       | 0.6442        | 0.5993         | **1.07x** | PASS ✓    |
| M=32       | 0.7658        | 0.6943         | **1.10x** | PASS ✓    |
| M=64       | 1.1182        | 1.0264         | **1.09x** | PASS ✓    |
| M=128      | 1.7230        | 1.7091         | **1.01x** | PASS ✓    |

**Average Speedup: 1.07x**  
**All Tests Passed: YES**  
**Error Tolerance: < 1e-2**

## Hardware Configuration

- **Device**: AMD Instinct MI300X VF
- **PyTorch Version**: 2.9.1+rocm6.4
- **Data Type**: torch.bfloat16
- **Test Configuration**: N=14336, K=4096, top_k=2, E=8

## Optimization Techniques

### 1. Larger BLOCK_SIZE_K1 for First Matmul (A @ W1)
- Increased from 64 to 128 for small/medium batches (M ≤ 64)
- Reduces loop iterations in the K-dimension
- Provides 7-10% speedup for smaller batch sizes

### 2. Optimized Configuration Selection
- Batch-size aware configuration tuning
- Conservative settings for large batches (M > 64) to ensure numerical stability
- Aggressive settings for small batches where benefits are most significant

### Optimized Configuration Table

| Batch Size Range | BLOCK_SIZE_K1 | BLOCK_SIZE_K2 | GROUP_SIZE_M |
|------------------|---------------|---------------|--------------|
| M ≤ 4            | 64            | 64            | 1            |
| 4 < M ≤ 16       | 128           | 64            | 2            |
| 16 < M ≤ 64      | 128           | 64            | 2            |
| M > 64           | 64            | 64            | 2            |

## Files Created

1. **Optimized Kernel**: `/root/aiter/aiter/ops/triton/moe_op_e2e_optimized.py`
   - Wrapper function with batch-size aware configuration
   
2. **Optimized Triton Kernel**: `/root/aiter/aiter/ops/triton/_triton_kernels/moe_op_e2e_optimized.py`
   - Core kernel implementation with optimization hints

3. **Unit Tests**: `/root/aiter/op_tests/triton_tests/moe/test_moe_e2e.py`
   - Comprehensive test suite for e2e_moe kernel

4. **Benchmark Script**: `/root/aiter/op_tests/triton_tests/moe/test_moe_e2e_benchmark.py`
   - Performance benchmarking with memory tracking

5. **Comparison Tests**: `/root/aiter/op_tests/triton_tests/moe/test_moe_e2e_optimized_comparison.py`
   - Side-by-side comparison of original vs optimized

## Usage

```python
from aiter.ops.triton.moe_op_e2e_optimized import e2e_moe_optimized, get_optimized_e2e_config

# Get optimized config for your batch size
config = get_optimized_e2e_config(M=32, N=14336, K=4096)

# Run optimized kernel
result = e2e_moe_optimized(
    A, W1, W2, Intermediate, C,
    A_scale, W1_scale, W2_scale,
    topk_weights, sorted_token_ids, topk_ids,
    expert_ids, num_tokens_post_padded,
    mul_routed_weight=True,
    top_k=2,
    use_fp8_w8a8=False,
    use_int8_w8a16=False,
    config=config,
)
```

## Correctness Validation

All optimized kernel outputs match the original kernel outputs within the specified tolerance:
- **Tolerance**: 1e-2 (absolute difference)
- **Test Method**: Direct comparison of output tensors
- **All batch sizes tested**: PASS

## Notes

- The optimized kernel maintains full compatibility with the original API
- For production use with very large batch sizes (M > 64), the speedup is minimal (~1%) as conservative settings are used for numerical stability
- The most significant speedups (7-10%) are achieved for small to medium batch sizes (M ≤ 64)

## Running the Benchmarks

```bash
# Run comparison benchmark
cd /root && source .venv/bin/activate
python /root/aiter/op_tests/triton_tests/moe/test_moe_e2e_optimized_comparison.py

# Run unit tests
python -m pytest /root/aiter/op_tests/triton_tests/moe/test_moe_e2e.py -v

# Run benchmark suite
python /root/aiter/op_tests/triton_tests/moe/test_moe_e2e_benchmark.py
```


