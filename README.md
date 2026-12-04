# AetherMind

### AI Software Engineering & Programming Intelligence

**A hybrid artificial intelligence research and development platform focused on building custom language models, code intelligence systems, and intelligent developer tools.**

![Project Status](https://img.shields.io/badge/Status-Model%20Architecture-blue)
![Visibility](https://img.shields.io/badge/Repository-Private-lightgrey)
![Primary Language](https://img.shields.io/badge/Primary%20Language-Python-3776AB)
![AI Framework](https://img.shields.io/badge/Framework-PyTorch-EE4C2C)

---

## Production deployment (this branch: `market-sale`)

This branch is the **production product**, live on Render:

- **API:** https://aethermind-api-5xm2.onrender.com (docs at `/docs`)
- **Site:** https://aethermind-site.onrender.com (landing, login, dashboard)

**What is live:**

- Customer accounts — email/password registration and login, TOTP
  two-factor authentication, self-service API keys — with per-tier
  monthly quotas enforced in code (14-day trial; Starter $14/mo;
  Pro $45/mo; Custom). Google and GitHub social login are enabled.
- Code search (`/v1/search`) over repositories the customer ingests —
  public git URLs, or private repos via Connect GitHub — with
  per-customer isolation and restart persistence (Postgres + Redis).
- Generation (`/v1/generate`) via the configured external
  OpenAI-compatible backend; the in-house model remains the research
  track (see §1 onwards).
- The coding agent (`/v1/agent/run`): plans a task against a
  customer's repo, proposes reviewed patches, and verifies them in a
  sandboxed build step. With the customer's explicit per-run opt-in
  it can also push the result to GitHub as a pull request (new branch
  only — never the default branch, never a merge).
- Billing: **Paddle** is the active payment provider (merchant of
  record). It activates when the operator sets the `PADDLE_*`
  environment variables — until then the billing endpoints honestly
  report "not configured" and no charge path exists. The earlier
  Paystack integration is dormant legacy code. See
  `docs/payments-setup.md`.

**Honest limits (not hidden):**

- The services run on Render's free tier: they spin down when idle
  and the first request after that takes ~a minute to wake.
- Generation capacity follows the external provider's free-model
  roster and daily caps until the operator buys credits.
- No email provider is configured yet: password resets are
  admin-issued and there is deliberately no fake "check your email"
  flow. See `docs/launch-essentials.md`.

The production services are managed in the Render dashboard; the
authoritative environment checklist is `docs/deployment.md` (product
definition: `docs/market-sale.md`). The `render.yaml` blueprint in
this repo creates only the separate free **demo** service
(`docs/render-demo.md`) — it does not describe production.

---

## 1. Overview

**AetherMind** is an AI research and engineering project focused on developing an intelligent system for software engineering and programming.

The project follows a hybrid AI architecture that combines:

- A custom language model developed and trained by the project.
- Optional open-weight models for extended capabilities.
- Code intelligence and repository analysis.
- Retrieval-augmented generation (RAG).
- Developer-oriented AI tools and controlled automation.

The long-term objective is to build an AI system capable of assisting with programming, understanding software projects, analyzing code, explaining technical concepts, identifying potential defects, and supporting software development workflows.

AetherMind is intended to be developed incrementally, beginning with foundational model research and progressing toward a complete developer-facing AI platform.

**Important:** AetherMind is under active development. Core model architecture and a minimal training loop are implemented and verified. Broader platform features remain development goals.

## 2. Vision

To develop an independently engineered AI system that understands programming concepts, assists software developers, and provides intelligent support throughout the software development lifecycle.

## 3. Primary Objectives

- Develop a custom Transformer-based language model.
- Build a dedicated tokenizer for programming and natural language.
- Establish a reproducible model-training pipeline.
- Experiment with pretraining and instruction fine-tuning.
- Develop programming-focused language capabilities.
- Integrate optional open-weight AI models.
- Build code retrieval and repository intelligence.
- Develop controlled AI-powered developer workflows.
- Establish reliable model evaluation and versioning.
- Deliver an accessible developer-facing application.

## 4. Planned Capabilities

### 4.1 Programming Assistance

- Code generation and completion.
- Code explanation.
- Programming concept explanations.
- Debugging assistance.
- Code refactoring suggestions.
- Documentation generation.
- Programming-language syntax assistance.

### 4.2 Software Engineering Intelligence

- Repository exploration.
- Source-code analysis.
- Project structure understanding.
- Dependency inspection.
- Code quality analysis.
- Test generation assistance.
- Technical documentation analysis.

### 4.3 Custom AI Model

- Custom tokenizer.
- Transformer architecture.
- Model pretraining.
- Instruction fine-tuning.
- Model checkpoint management.
- Inference and generation.
- Model evaluation and benchmarking.

### 4.4 Retrieval and Context Management

- Document indexing.
- Source-code indexing.
- Semantic retrieval.
- Context-aware responses.
- Repository-grounded question answering.
- Retrieval-augmented generation.

### 4.5 Developer Automation

- Controlled file analysis.
- Test execution through isolated environments.
- Development workflow assistance.
- Tool calling.
- Multi-step task planning.
- Human approval for sensitive operations.

### 4.6 Hybrid Model Integration

AetherMind will support an extensible model integration layer.

It will allow the custom model to operate alongside optional open-weight models where additional capabilities are required.

The system will distinguish between:

- The custom AetherMind model.
- External model integrations.
- Retrieval and tool-based capabilities.

This separation will make it possible to evaluate the project's own model independently.

## 5. Technology Stack

| Component | Proposed Technology |
|---|---|
| Primary Language | Python |
| Deep Learning | PyTorch |
| Model Architecture | Decoder-only Transformer |
| Tokenization | BPE / SentencePiece |
| Data Processing | NumPy / Pandas |
| Model Training | PyTorch training pipelines |
| Fine-tuning | Supervised fine-tuning / PEFT |
| Backend API | FastAPI |
| Frontend | Next.js / React |
| Frontend Language | TypeScript |
| Database | PostgreSQL |
| Vector Search | FAISS initially |
| Cache and Queues | Redis |
| Experiment Tracking | MLflow |
| Testing | Pytest / integration testing |
| Containerization | Docker |
| CI/CD | GitHub Actions |
| Compute | Local and cloud GPU resources |

Technology selections may evolve as research and implementation requirements become clearer.

## 6. System Architecture

AetherMind is planned as a modular hybrid AI system.

### Model Layer
- Custom tokenizer.
- Custom Transformer model.
- Model training and fine-tuning.
- Model inference.
- Checkpoint and version management.

### Intelligence Layer
- Code intelligence.
- Retrieval-augmented generation.
- Context management.
- Model routing.
- Tool orchestration.

### Application Layer
- FastAPI backend.
- Developer-facing web interface.
- Authentication and user management.
- API and project management.

### Infrastructure Layer
- PostgreSQL.
- Redis.
- Model and dataset storage.
- Local development environment.
- Cloud GPU training infrastructure.
- Monitoring and experiment tracking.

## 7. Proposed Repository Structure

```text
aethermind-ai-engineering/
│
├── apps/
│   ├── web/
│   └── api/
│
├── packages/
│   ├── model-core/
│   ├── tokenizer/
│   ├── inference/
│   ├── model-router/
│   ├── code-intelligence/
│   ├── agent-engine/
│   └── evaluation/
│
├── training/
│   ├── configs/
│   ├── data/
│   ├── pretraining/
│   ├── finetuning/
│   ├── checkpoints/
│   └── scripts/
│
├── datasets/
│   ├── raw/
│   ├── processed/
│   ├── curated/
│   └── manifests/
│
├── infrastructure/
│   ├── docker/
│   ├── cloud/
│   └── monitoring/
│
├── experiments/
│   ├── architecture/
│   ├── tokenizer/
│   └── training/
│
├── docs/
│   ├── architecture/
│   ├── research/
│   ├── data-governance/
│   ├── model-cards/
│   └── api/
│
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── model/
│   └── security/
│
├── scripts/
├── .env.example
├── .gitignore
├── pyproject.toml
├── docker-compose.yml
└── README.md
```

This structure is a proposed starting point and will be introduced progressively.

## 8. Model Development Approach

AetherMind will use a hybrid development strategy.

### Custom Model Development

The project will implement and train a small language model using a Transformer architecture.

Initial research will cover:

1. Tokenization.
2. Embeddings.
3. Positional information.
4. Self-attention.
5. Feed-forward networks.
6. Transformer blocks.
7. Autoregressive language modeling.
8. Training and validation.
9. Text generation.
10. Instruction fine-tuning.

### Open-Weight Model Integration

Optional open-weight models may be integrated to provide stronger capabilities while the custom model is being developed.

These integrations will be modular and will not replace the project's custom model research.

### Hybrid Intelligence

The system will combine model inference with retrieval, repository context, and controlled developer tools.

The custom model's performance will be measured separately from the capabilities supplied by external models and tools.

## 9. Compute Strategy

AetherMind will use a hybrid local and cloud development environment.

**Local environment**
- Application development.
- Model architecture implementation.
- Small-scale experiments.
- Unit and integration testing.
- Lightweight inference.

**Cloud environment**
- Larger training experiments.
- GPU-intensive pretraining.
- Fine-tuning.
- Evaluation at larger scale.
- Model artifact storage.

Initial model size and training configuration will depend on measured compute availability.

## 10. Data Governance

Training and evaluation datasets must be handled responsibly.

Planned practices include:

- Verify dataset sources and usage licences.
- Document dataset provenance.
- Remove duplicate and low-quality examples.
- Exclude exposed credentials and secrets.
- Protect personal and confidential information.
- Separate training, validation, and test datasets.
- Keep dataset manifests and processing records.
- Respect applicable source-code licences.

## 11. Security Principles

- Secure API authentication and authorization.
- Secrets stored outside source control.
- Input validation and request limits.
- Isolation of generated-code execution.
- Restricted tool permissions.
- Human approval for sensitive operations.
- Audit logging.
- Protection of private repositories and source code.
- Evaluation against prompt injection and unsafe tool use.

## 12. Testing and Evaluation

AetherMind will use measurable evaluation rather than relying only on subjective demonstrations.

Planned evaluation areas:

| Area | Evaluation |
|---|---|
| Language Modeling | Validation loss and perplexity |
| Code Generation | Compilation and execution tests |
| Code Completion | Completion accuracy |
| Debugging | Correctness of proposed fixes |
| Code Explanation | Technical accuracy |
| Retrieval | Relevance and retrieval quality |
| Tool Use | Successful and safe tool execution |
| Reliability | Reproducibility and error rates |

Evaluation datasets will be held out from training to reduce data leakage and misleading results.

## 13. Development Roadmap

### Phase 1 — Research and Architecture
- [x] Establish project identity.
- [x] Define AI specialization.
- [x] Select hybrid development approach.
- [x] Establish proposed technology stack.
- [x] Define initial system architecture.
- [x] Inspect available hardware.
- [ ] Finalize initial model specification.
- [x] Document data and licensing strategy. (see docs/data-governance/licensing-strategy.md)

### Phase 2 — Development Foundation
- [x] Create repository structure.
- [x] Configure Python development environment.
- [x] Configure PyTorch.
- [ ] Establish local and cloud compute workflows.
- [ ] Configure experiment tracking.
- [x] Create initial test infrastructure.

### Phase 3 — Tokenizer Development
- [ ] Select initial training corpus.
- [ ] Prepare and clean datasets.
- [x] Implement tokenizer training pipeline.
- [x] Train initial tokenizer.
- [x] Evaluate tokenization quality.
- [x] Version tokenizer artifacts.

### Phase 4 — Custom Transformer Development
- [x] Implement embeddings.
- [x] Implement causal self-attention.
- [x] Implement Transformer blocks.
- [x] Implement language-model output head.
- [x] Build generation functionality.
- [x] Write architecture tests.
- [x] Verify forward and backward passes.

### Phase 5 — Model Training
- [x] Build reproducible training pipeline. (minimal version)
- [x] Configure training and validation datasets. (chronological split in train_lm.py)
- [x] Implement checkpointing. (best/last/final + resumable trainer state)
- [ ] Run initial training experiments. (at meaningful scale, beyond smoke tests)
- [x] Monitor training metrics. (lightweight JSONL run logging; MLflow still tracked under Phase 2)
- [ ] Evaluate model performance.
- [ ] Document experimental results.

### Phase 6 — Programming Specialization
- [ ] Curate programming datasets.
- [ ] Prepare instruction examples.
- [ ] Implement supervised fine-tuning.
- [ ] Evaluate code generation.
- [ ] Evaluate code explanation.
- [ ] Evaluate debugging assistance.
- [ ] Compare model versions.

### Phase 7 — Hybrid AI Integration
- [x] Implement model router. (packages/model_router: explicit selection, task routes, opt-in fallback)
- [x] Integrate an optional open-weight model. (generic OpenAI-compatible backend; no specific model validated yet)
- [x] Implement code retrieval. (packages/code_intelligence: identifier-aware BM25; embedding-based semantic retrieval still planned; not yet exposed via the API)
- [x] Add repository indexing. (RepoIndex: scan, chunk, search, save/load; files containing secrets are never indexed)
- [ ] Implement context management.
- [ ] Add controlled tool execution.

### Phase 8 — Application Development
- [ ] Develop FastAPI services.
- [ ] Build the Next.js interface.
- [ ] Implement authentication.
- [ ] Add conversation management.
- [ ] Implement project and repository views.
- [ ] Connect the application to model inference.

### Phase 9 — Evaluation and Deployment
- [ ] Run model benchmarks.
- [ ] Conduct security testing.
- [ ] Test inference performance.
- [ ] Optimize model serving.
- [ ] Prepare deployment infrastructure.
- [ ] Publish technical documentation.
- [ ] Release an initial development version.

## 14. Current Project Status

| Area | Status |
|---|---|
| Project Identity | Defined |
| AI Specialization | Defined |
| Development Approach | Defined |
| Technology Stack | Proposed |
| Architecture | Proposed |
| Hardware Assessment | Done (CPU-only local machine; see docs/research/hardware-assessment.md) |
| Tokenizer | In Progress (trained on a small seed corpus; needs a real, licensed corpus next) |
| Custom Model | Architecture complete + minimal training loop (TINY verified) |
| Training Pipeline | Resumable checkpointing + JSONL metrics logging (train_lm.py); needs a real-scale run |
| Hybrid Integration | In Progress (model router, optional external backend, BM25 code retrieval and repository indexing done; API exposure, context management and tools not started) |
| Web Application | API live (/v1/generate with model routing, /v1/models, /v1/model) |
| Deployment | Not Started |

**Current stage:** Model Architecture + initial training loop (Phase 4 largely complete).

## 15. Project Principles

AetherMind will prioritize:

- Independent engineering and experimentation.
- Transparent model evaluation.
- Reproducible research.
- Responsible data usage.
- Modular architecture.
- Security and privacy.
- Practical developer value.
- Continuous improvement.

## 16. Project Author

**Samuel Ekpo**

Software Engineering | Artificial Intelligence | Cybersecurity | AI & Automation

- GitHub: [SamuelEkpo](https://github.com/SamuelEkpo)
- Instagram: [@samuelekpo.dev](https://www.instagram.com/samuelekpo.dev/)
- X: [@Blackvillian187](https://x.com/Blackvillian187)
- Email: [samueljackie157@gmail.com](mailto:samueljackie157@gmail.com)

## 17. Copyright

Copyright © 2026 Samuel Ekpo. All rights reserved.

This repository is private. No permission is granted to copy, distribute, modify, or commercially use this project without the author's explicit authorization.

---

**AetherMind — Engineering intelligence, one model at a time.**
