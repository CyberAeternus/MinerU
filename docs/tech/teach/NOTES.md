# Teaching Notes

## User preferences

- **Language**: Chinese explanations; keep technical identifiers and source paths in English.
- **Depth**: source-level accuracy. Prefer reading real code over marketing or blog summaries.
- **Format**: step-by-step; detailed flowcharts; rigorous comments on code snippets.
- **Reference style**: printable, Tufte-like HTML; cheat sheets should be reusable across sessions.
- **Location**: teaching workspace lives under `docs/tech/teach/` so it stays alongside the project's other engineering docs and does not pollute the repository root.

## Working environment

- Windows 11, Git Bash.
- Conda environment `mineru` (Python 3.12.16), MinerU 4.4.4 installed editable from this repository (synced 2026-12-12).
- GPU optional; CPU-first assumptions for lessons.
- GitHub network is intermittent through a local proxy. Lessons must work fully offline (no CDN dependencies, no live fetches required).
- Markdown documents (`MISSION.md`, `RESOURCES.md`, `NOTES.md`, learning records) are rendered to styled HTML with `python docs/tech/teach/build_md_html.py`; edit the `.md` source, then rerun the script.

## Teaching approach

- Start from the mission: be able to extend the fork safely.
- Use the repository's own `docs/next/` and source as the primary sources.
- One tightly-scoped lesson at a time; retrieval practice (quizzes) before moving on.
- Reference documents carry the compressed, printable knowledge; lessons carry the skill.
- Record genuine understanding in `learning-records/`, not mere coverage.
- Course shape: mainline 01–09 → model runtime 13 → application 14–15 → finetune 10–12 + acceptance 16 → operations 17. Use `reference/study-plan.html` for routes and evidence standards.

## Session log

- 2026-11-07: Workspace created. Initial course starts with tracing a PDF and choosing a tier.
- 2026-11-24: Expanded the course to 17 lessons. Added model runtime/VLM engine (13), batch pipeline and field extraction (14), small-image OCR extension (15), finetune evaluation and quantization (16), deployment and operations (17), plus `reference/study-plan.html` and `reference/faq.html`. Fixed error-schema and quiz defects found during the review. All quizzes remain unattempted; no new competency evidence yet.
- 2026-12-05: Merged upstream 4.3.0 into the docs branch and refreshed the course. Updated version stamps to 4.3.0; documented ONNX auto 6 GB discrete-GPU threshold and the process runtime device snapshot, Router/WebUI managed-worker default `auto`, `/v1/health` `runtime.device`, `--task-timeout` with `task_timeout`/`worker_restarted`, `resource_limit`/`unsupported_source`, Flash TXT per-page layout fallback threshold, LLM partial title leveling, engine health (`engine_dead`/`engine_unavailable`), PDF `PdfLayout` AUTO/ORIGINAL/REFLOW semantics, and new CLI/env/config entries.
- 2026-12-05: Added `reference/env-setup.html` (Windows conda + uv environment cheat sheet); linked it in the top navigation of all workspace pages. While writing it, found the conda env's editable install still pointed to `C:\pro\src\mineru` (4.1.7), not this repository (4.3.0) — synced afterwards: editable repointed to this repo, docvortex 0.7.2, vl-utils 2.0.9, `pip check` clean. Verification gotcha recorded in the cheat sheet: run `import mineru` from outside the repo directory, or cwd shadowing hides the editable path.
- 2026-12-05: Consolidated the 1047-line one-shot engineering log `docs/tech/github-network-and-push-solution.md` (retired from the repo) into `reference/git-network.html`. Kept: four-layer diagnosis model (DNS/transport/Git-protocol/auth), diagnostic decision tree, origin+mirror read/write topology, PAT + GCM credential practice (approve/fill/reject, host-level caching gotcha, helper isolation), transport mechanics (no Windows system proxy for git, URL-scoped config, credential helper protocol, TUN+fake-IP, mirror read-only forwarding), retry idempotency, pre-push checklist, troubleshooting matrix. Dropped: session timeline, transient commit hashes, one-time observations. Updated to current state: fork now `CyberAeternus/MinerU` (origin URL embeds `Odin@`), mirror via gh-proxy, repo-scoped proxy `127.0.0.1:7892`; verified mirror ls-remote and proxied origin ls-remote on 2026-12-05.
- 2026-12-12: Merged master (MinerU 4.4.4) into the docs branch and refreshed the course. Version stamps to 4.4.4 everywhere; index sync callout rewritten for 4.4. New content: long-page/long-image pagination (lesson 05 new §5: `PaginationPlan`/`PreparedPaginatedPdf`, migration 004 `pagination_plan_sha256`, `coordinate_page_count` retry, `stale_cache`, batch supersede; lesson 15 boundary callout — long images go through pagination, not the OCR bypass); `stale_cache` row and unicode-map post-OCR routing in lesson 09; Router lease-read-deadline / httpx pool / health-probe isolation notes in lessons 07/17; vLLM extra `>=0.29,<0.31` and Docker base v0.30.0 in lessons 17/commands; layout Lanczos resize and hub-kernel notes in lesson 13; glossary + FAQ + architecture map + study-plan + commands updated. Env synced: docvortex 0.8.7, mineru 4.4.4, +pytest-xdist/execnet, `pip check` clean. All quizzes still unattempted; no new competency evidence yet.
