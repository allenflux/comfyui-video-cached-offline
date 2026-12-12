# Packaging & Hardening Summary — `comfyui-video-cached-offline`

| Field | Value |
| --- | --- |
| Package Name | `comfyui-video-cached-offline` |
| Version | `1.0.1` |
| PublisherId | `thirdparty` |
| Python Files Modified | `0` / `11` |
| OOM Preflight Call Sites Guarded | `0` |
| HuggingFace Calls Hardened (`local_files_only=True`) | `0` |
| Runtime `pip` Calls Neutralized | `0` |
| `torch.cuda.empty_cache()` Guarded | `0` |
| Public Sanitization | 单测内网IP示例脱敏 |
| Non-Runtime Bloat / Venv Files Stripped | `1` |
| Syntax Check (`compile` all `.py`) | **PASS** (`0` compiled) |
| Strict Public Safety Scan (text + binary) | **PASS** (0 internal domains/IPs/secrets) |
