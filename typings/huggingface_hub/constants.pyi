"""Minimal stub for the `huggingface_hub.constants` symbols Forage touches.

`typings/huggingface_hub/__init__.pyi` shadows the real package for pyright, so
every submodule this repository imports needs a declaration here or the import
does not type-check at all. Per `typings/README.md`, that declaration stays as
small as the callers allow: one name per symbol used.

`HF_HUB_OFFLINE` is the constant the `HF_HUB_OFFLINE` environment variable
ultimately sets. `huggingface_hub` samples the variable **at import time**, so
setting it in a running process does nothing — `model_fetcher._offline_hub()`
assigns the constant directly instead, scoped to a warm-path load, to stop the
library's best-effort harness-registry request from reaching the network.

`HF_HUB_DISABLE_SHARED_BLOBS` (huggingface_hub 2.x) is sampled the same way;
`model_fetcher._download_from_hub()` sets it before every download so Xet files
stay inside the model's own directory, where the verifier and quarantine need them.
"""

HF_HUB_DISABLE_SHARED_BLOBS: bool
HF_HUB_OFFLINE: bool
