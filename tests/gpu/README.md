# GPU tests

This repository has no GPU-dependent code. The gateway can be exercised with
mock or CPU upstreams. Real NVIDIA hardware is only relevant to the upstream
inference servers (vLLM, SGLang, Triton), not to this gateway.

Any hardware-specific tests added here must carry `@pytest.mark.gpu` and must
document prerequisites. They are excluded from the default test run.