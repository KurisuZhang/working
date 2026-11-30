# Project1 Character Swap Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans; implement in this session. User explicitly approved the design and implementation.

**Goal:** Deliver an importable single-pass H3 Character Swap workflow, prepared 124-frame guide, and reproducible server instructions.
**Architecture:** Derive core nodes and sampling recipe from the pinned upstream workflow, replace virtual connections with explicit links, remove unused branches. Use original audio only at final assembly. Keep source assets and model manifest untouched.
**Tech Stack:** Python stdlib, ComfyUI v0.42.1 schema, FFmpeg/PyAV for media inspection and preparation.
**Spec:** User-approved plan in this chat, reproduced by the constraints below.

## Global Constraints
- Ref2VA + Character Swap v1.1 strength 1.0 + DMD Ref2VA 8-step; no substitution with existing 4-step LoRA.
- Grey-suit image is the sole reference. Second photo is for visual identity checking only.
- 24 fps / 124 frames; frame_idx=0; preserve guide aspect ratio without stretching.
- No automatic prompt, second pass or generated soundtrack. Verify FP16/INT8 VAE support before choosing.
- Original JSON and media remain unchanged. No claim of GPU validation without execution evidence.

## Review Focus
- Dangling graph ports / wrong dynamic reference input → graph and API contract tests.
- Model defaults differ between widget representations → test emitted import/API agreement.
- Short/silent source and nonzero clip offset → reject short clips; align original audio, support absent audio.
- Unavailable model or node → read-only server preflight reports missing entries before submission.
- Cropping removes useful head detail / wrong scene selection → inspect contact sheet and selected short clip.

## Tasks
- [x] 1. Inspect pinned node definitions, model revisions, original video metadata and scene samples; choose a continuous short clip.
- [x] 2. Add failing contract tests for generated workflow and media commands, then implement `scripts/project1_workflow.py`; deliver UI + API JSON, prompt and asset manifest in `project1/`.
- [x] 3. Implement reproducible short-clip preparation and read-only preflight, verify actual prepared clip duration/frames/audio, and document downloads and operation.
- [x] 4. Run project suite, static graph validation and fresh review; record GPU/frontend limitations.

## Execution record
- Not a Git repository: no branch/worktree/commit operations apply. All additions stay in the authorized workspace.
- User requested execution of the complete plan; no additional plan approval required.

- Task 1 complete: inspected fixed node sources and INT8 VAE header; selected 12.5–17.666667s from visual samples and scene candidates.
- Task 2 complete: 5 contract tests observed failing before implementation, then passed; 22 core nodes / 28 explicit links.
- Task 3 complete: actual source decoded; 124-frame guide plus 248000-sample WAV prepared and inspected; silent-source integration test passed.
- Task 4 complete locally: 24 tests passed with media dependencies, upstream hashes unchanged; independent reviewer found no blocking defects. Frontend/GPU validation remains unavailable.
- Ruling: reuse existing INT8 VAE — fixed v0.42.1 code and weight header support encoding/decoding — quality/VRAM still need actual GPU testing.
- Ruling: replace unused independent Empty latent with the identical-shaped R2V latent; remove attention backend override and all auxiliary plugins — fewer dependencies; default attention performance must be measured on server.
- Ruling: do not download 2.37GB of server LoRAs to this Mac; deliver pinned, checksum-verified download instructions because server connection timed out.
- Final minor deferred: output copy failure may leave a partial directory; sources remain safe, retry requires a new directory. Comment and README describe this accurately.
