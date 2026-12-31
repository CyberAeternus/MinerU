# MinerU Teaching Resources

> Version baseline: MinerU 4.5.8 (repository `master`). Prefer the repository's own docs and source over external summaries.

## Knowledge

- [Internal reference: `docs/tech/teach/reference/env-setup.html`](reference/env-setup.html)
  The workspace environment cheat sheet: conda + uv setup, editable repointing/version sync, Git Bash activation, troubleshooting table. Use for: all environment questions before starting lessons.
- [Internal reference: `docs/tech/teach/reference/git-network.html`](reference/git-network.html)
  Restricted-network Git workflow: four-layer diagnosis model, read/write remote topology (origin + gh-proxy mirror), PAT + Git Credential Manager, troubleshooting matrix, and transport mechanics (proxy config, credential helper protocol, TUN/fake-IP, mirror forwarding). Use for: fetch/push/auth questions and failures.
- [Internal doc: `docs/next/architecture.md`](../../next/architecture.md)
  The authoritative short description of current call relationships and ownership boundaries. Use for: DocVortex vs MinerU split, service responsibilities, local document-library chain.
- [Internal doc: `docs/next/code-map.md`](../../next/code-map.md)
  Module-to-responsibility map and the two main call chains. Use for: orienting a change to the right package.
- [Internal doc: `docs/next/tiers.md`](../../next/tiers.md)
  Tier/effort semantics, per-entry default selection, service tier ceilings, and fallback rules. Use for: any "which tier?" or "why did it choose this tier?" question.
- [Internal doc: `docs/next/workflows.md`](../../next/workflows.md)
  End-to-end workflows for stateless parsing, HTTP Tasks, Doclib, scan/watch, and rendering. Use for: entry-point behaviour and lifecycle.
- [Internal doc: `docs/next/config.md`](../../next/config.md)
  Two-phase configuration model, precedence, runtime KV keys, remote VLM, LLM-aided postprocess. Use for: configuration and deployment questions.
- [Internal doc: `docs/next/invariants.md`](../../next/invariants.md)
  Non-negotiable implementation invariants (privacy, ownership, protocol, locators). Use for: judging whether a proposed change is safe.
- [Internal doc: `docs/next/pitfalls.md`](../../next/pitfalls.md)
  Current 4.x traps: per-entry default tiers, backend vs tier, compatibility boundary, error/cancel semantics. Use for: avoiding 3.x habits.
- [Internal doc: `docs/next/model-assets.md`](../../next/model-assets.md)
  Model repos, required files, GGUF main/mmproj, backend selection, offline runs. Use for: engine/weights/deployment questions.
- [Internal doc: `docs/next/onnx-device.md`](../../next/onnx-device.md)
  4.5 ONNX device selection: Windows ML/DirectML, WebGPU, Intel architecture policy, table structure models, Plus-M Lite device rules. Use for: GPU/runtime and model-provider questions.
- [Internal decision: `docs/next/decisions/0037-visual-block-bounds.md`](../../next/decisions/0037-visual-block-bounds.md)
  Middle JSON 2.1 visual parent vs body bounds (body required for PDF/OFD, parent = body + bound captions/footnotes). Use for: schema-2.1, cropping and coordinate questions.
- [Contributing guide: `CONTRIBUTING.md`](../../../CONTRIBUTING.md) and [`CONTRIBUTING_zh-CN.md`](../../../CONTRIBUTING_zh-CN.md)
  Contribution workflow plus sample and AI verification rules added in 4.5.7. Use for: preparing and validating changes to the fork.
- [Internal doc: `webui/README.md`](../../../webui/README.md)
  The standalone `mineru-webui` package: install, local preview assets, embedding and `preview_assets_route`. Use for: UI/preview integration questions.
- [Internal docs: `docs/next/cli/`](../../next/cli/)
  `mineru-kit api-server`, `vlm-server`, `router`, `models`, `mineru server`, `mineru parse/read`. Use for: exact options and lifecycle.
- [Internal docs: `docs/next/api/`](../../next/api/)
  Tasks endpoints, responses/errors, Router admin, health/models/tiers. Use for: protocol-level integrations.
- [Internal SDK docs: `docs/next/sdk/parser.md`](../../next/sdk/parser.md) and [`parse-result.md`](../../next/sdk/parse-result.md)
  Public SDK contract for `parse()` / `MinerUParser` / `ParseResult`. Use for: API-level questions and examples.
- [Source: `mineru/parser/`](../../../mineru/parser/)
  Input preparation, tier mapping, page ranges, local/remote parser facades. Use for: what happens before analysis.
- [Source: `mineru/backend/analyze.py`](../../../mineru/backend/analyze.py)
  The unified analysis facade and `ModelJson` construction. Use for: routing and metadata questions.
- [Source: `mineru/backend/analysis/pdf/`](../../../mineru/backend/analysis/pdf/)
  PDF window orchestration, layout, native text, OCR, formulas, tables, inline recognition. Use for: the core inference pipeline.
- [Source: `mineru/model/`](../../../mineru/model/)
  Model assets, runtime selection, device policy, VLM engines, local model lifecycle. Use for: engine and hardware questions.
- [Source: `mineru/render/`](../../../mineru/render/)
  Nine render targets and option contracts. Use for: output-format changes.
- [Source: `mineru/doclib/`](../../../mineru/doclib/)
  Stateful library: SQLite, ingest, queue, execution, content read, locators, background workers. Use for: caching, reading, and library services.
- [Source: `mineru/tasks/`](../../../mineru/tasks/) and [`mineru/kit/`](../../../mineru/kit/)
  HTTP task protocol, Router, file-parse wrapper. Use for: service integration.
- [Source: `webui/mineru_webui/`](../../../webui/mineru_webui/) (4.5)
  Standalone WebUI/Gradio package, offline document previews, `document_io` host protocol. Use for: UI changes and embedding.
- [Project constraints: `AGENTS.md`](../../../AGENTS.md)
  Import rules, lazy loading, determinism, DocVortex boundary, lint/format policy. Use for: making changes that fit the codebase.
- [User-facing README (Chinese)](../../../README_zh-CN.md)
  Tiers, model-engine matrix, install paths, agent guidance. Use for: product-level framing and tier trade-offs.
- [Official documentation](https://opendatalab.github.io/MinerU/)
  Published user docs (quick start, usage, reference, migration). Use for: stable public behaviour.
- [DocVortex repository](https://github.com/myhloli/docvortex)
  The shared document layer. Use for: native-format parsers, schema, deterministic postprocess, generic renderers. Do not read its private internals for MinerU product questions.
- [OmniDocBench](https://github.com/opendatalab/OmniDocBench)
  Standard document-parsing benchmark. Use for: general regression comparisons; not a substitute for your business target set.
- [vLLM OpenAI-compatible server](https://docs.vllm.ai/en/stable/serving/openai_compatible_server/)
  Serving and quantization options for remote VLM. Use for: deployment and quantized-model acceptance.
- [llama.cpp](https://github.com/ggml-org/llama.cpp)
  `convert_hf_to_gguf.py` and `llama-quantize` for GGUF main/mmproj. Use for: local llama.cpp deployment.
- [MinerU GitHub repository](https://github.com/opendatalab/MinerU)
  Issues, discussions, release notes. Use for: known bugs, migrations, and design context.

## Python language (for lessons 18–20)

- [Official: Python Language Reference](https://docs.python.org/3/reference/)
  Authoritative grammar and semantics. Use for: syntax questions.
- [Official: The import system](https://docs.python.org/3/reference/import.html)
  Packages, finders, relative imports, `__path__`. Use for: "where does this import resolve?"
- [Official: PEP 562 — module `__getattr__`/`__dir__`](https://peps.python.org/pep-0562/)
  The mechanism behind `mineru/__init__.py` lazy exports. Use for: import-cost and public-API questions.
- [Official: Packaging Python Projects](https://packaging.python.org/en/latest/tutorials/packaging-projects/) and [Entry points spec](https://packaging.python.org/en/latest/specifications/entry-points/)
  Modern `pyproject.toml` workflow and `[project.scripts]` semantics. Use for: layout, entry points, metadata.
- [Official: Data classes](https://docs.python.org/3/library/dataclasses.html) and [Coroutines and Tasks](https://docs.python.org/3/library/asyncio-task.html)
  Dataclass and async semantics used throughout the repo. Use for: language-level questions.
- [pytest documentation](https://docs.pytest.org/en/stable/) and [Ruff documentation](https://docs.astral.sh/ruff/)
  The project's configured test runner and linter. Use for: test and style questions.

## Wisdom (Communities)

- [GitHub Discussions — opendatalab/MinerU](https://github.com/opendatalab/MinerU/discussions)
  High-signal venue for tier trade-offs, deployment questions, and quality comparisons. Use for: questions that need practitioner experience.
- [GitHub Issues — opendatalab/MinerU](https://github.com/opendatalab/MinerU/issues)
  Bug reports and reproduction cases. Search before filing; include version, hardware, tier, and logs.
- [Discord — MinerU](https://discord.gg/Tdedn9GTXq)
  Real-time community chat. Use for: quick troubleshooting and deployment experience. Ask before joining.
- [ModelScope community portal](https://mineru.net/community-portal/)
  Chinese-language community portal. Use for: model and deployment discussions in Chinese.

## Gaps

- No official deep-dive on the PDF processing-window orchestration or inline-formula VLM fallback; the source and `docs/next/tiers.md` are the authority.
- Router internals (worker discovery, leases) have no standalone doc; read `mineru/kit/router/`.
- No in-repo training or evaluation harness; lesson 16 provides a minimal A/B skeleton, but production metrics (TEDS, business field F1) need external tooling.
- DocVortex's internal implementation is out of scope until the public boundary is insufficient.
