# EDITH

> **Enhanced Digital Intelligence for Tactical Handling**

A modular AI Operating System built to evolve into a general-purpose autonomous intelligence platform.

Unlike traditional AI assistants, EDITH separates reasoning, planning, memory, execution, perception, and tool usage into independent modules. This modular architecture enables the system to scale without requiring major rewrites, making it suitable for long-term development toward autonomous intelligence.

---

# Vision

EDITH aims to become an extensible AI operating system capable of:

- Autonomous reasoning
- Intelligent task planning
- Cybersecurity operations
- Automation
- Computer Vision
- Voice Interaction
- Robotics
- Hardware Integration

The project focuses on creating a production-grade architecture where each capability exists as an independent module working together through a unified execution runtime.

---

# Current Development Status

| Component | Status |
|-----------|--------|
| Modular Architecture | 🚧 In Progress |
| Configuration System | ✅ Implemented |
| Structured Logging | ⬜ Planned |
| Event System | ⬜ Planned |
| Request, Task, and Result Models | ✅ Implemented |
| Core Runtime | ✅ Implemented |
| Context Interface | ✅ Implemented (in-memory) |
| Provider-Neutral Intelligence Boundary | ✅ Implemented |
| Local LLM Integration | ✅ Ollama with Qwen3 0.6B |
| Execution Adapter | ✅ Implemented |
| Tool Registry | ✅ Implemented (discovery only) |
| WHOIS Integration | ✅ Implemented |
| Network Scanner | ✅ Implemented |
| Planning Engine | ⬜ Planned |
| Reasoning Engine | 🚧 Basic rule-based helpers |
| Persistent Memory | ⬜ Planned |
| Computer Vision | ⬜ Planned |
| Voice Assistant | ⬜ Planned |
| Hardware Platform | ⬜ Planned |

---

# Architecture

```text
 User input
     │
     ▼
 RequestManager ──► validated RequestModel
                          │
                          ▼
                    CoreRuntime
                         │
                         ▼
                 IntelligenceEngine
                         │
                         ▼
                  OllamaProvider
                         │
                         ▼
                  Qwen3 0.6B
                         │
                         ▼
             validated structured result
                  /           \
        response/clarify     tool proposal
              │                  │
              ▼                  ▼
          CLI output       capability unavailable
```

The runtime and task registry are synchronous and process-local. Planning, event
delivery, tool dispatch and authorization, and persistent memory are not
implemented yet. The default CLI uses Ollama for interpretation. The legacy
command adapter and scanner/WHOIS functions remain available for compatibility,
but model proposals are not routed through that legacy executor.

---

# Core Components

## Configuration

Centralized configuration management for application-wide settings.

---

## Logging

Structured application logging is planned; current CLI messages use standard output.

---

## Event System

An event-driven publish-subscribe system is not implemented yet.

---

## Runtime

Responsible for task lifecycle management and execution flow.

---

## Intelligence Layer

`ModelProvider` is a synchronous, provider-neutral contract for text generation,
structured generation, and health checks. `OllamaProvider` implements it using
Ollama's native `/api/chat` endpoint with non-streaming generation, structured
JSON schemas, and `think: false`. Implementations accept shared `ModelMessage`
and `ModelProviderConfig` types and return a `ModelResponse`. Provider failures
use standardized intelligence exceptions.

`IntelligenceEngine` accepts a validated `RequestModel` and optional,
caller-selected JSON conversation context. It uses a structured model
classification step, then generates conversational text or requests a
category-specific structured result. Pydantic validates every structured
classification, clarification, and action proposal. Results explicitly
distinguish:

- `ConversationResponse` for conversational replies.
- `ToolRequestResponse` containing a validated `ActionProposal`.
- `ClarificationResponse` when information is missing.

An `ActionProposal` identifies a capability, JSON arguments, an explanation,
a requested permission level, and optional execution metadata. It is only a
proposal: the requested permission is not authorization. The intelligence
engine does not call tools, access the filesystem, run shell commands, perform
network operations, or make policy decisions. A separate execution and policy
boundary must resolve a proposed tool against the registry, validate its
tool-specific input model, authorize it, and execute it. Unknown or unregistered
tools must never be dispatched.

`MockProvider` is a scripted provider for unit tests and local development. It
can return valid or malformed responses and standardized timeout/unavailable
errors. It is not wired as a default or production provider.

### Ollama setup and running EDITH

Install Ollama for Windows and pull the configured model:

```powershell
ollama pull qwen3:0.6b
```

Ollama usually runs as a background service on Windows. If it is not already
running, start it in a separate terminal:

```powershell
ollama serve
```

Configure `.env` at the repository root with these values. If `.env` already
exists, edit or merge the settings rather than overwriting it:

```dotenv
LLM_PROVIDER=ollama
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=qwen3:0.6b
OLLAMA_TIMEOUT=60
```

Verify that Ollama reports the model:

```powershell
Invoke-RestMethod http://localhost:11434/api/tags
```

Then launch EDITH from the repository root:

```powershell
.\.venv\Scripts\python.exe main.py
```

At startup EDITH checks Ollama availability and model installation. If either is
unavailable, it prints a warning and remains open; requests report the provider
error instead of silently falling back to `MockProvider`.

The CLI uses `CoreRuntime.interpret(...)` for normal input. It can answer
conversational questions, ask for clarification, or return validated tool
proposals. There is not yet a secure capability executor or authorization
policy connected to these proposals, so the CLI explicitly reports the
capability as unavailable and performs no action. The existing scanner, WHOIS,
and `LegacyCommandAdapter` code remain available through the legacy runtime
execution path, but are not automatically dispatched from model proposals.
Qwen3 0.6B is a small model and may produce imperfect interpretations or
answers; EDITH validates structured output but does not claim that model
interpretation is infallible.

---

## Planner

Planning and task decomposition are future work; the current runtime creates one
task per request.

---

## Reasoner

Current reasoning helpers provide static explanations and suggestions for scan
results; model-based strategy selection is future work.

---

## Memory

The context interface currently wraps process-local memory. Persistent memory is
future work.

---

## Execution Adapter

Bridges the runtime to the existing command parser and controller. The
capability registry is currently discovery-only; permission checks and registry
dispatch are future work.

---

## Execution Engine

Coordinates request validation, task lifecycle, context access, execution, and
standardized results. It does not contain command-specific business logic.

---

# Features

- Modular AI Architecture
- Validated Requests and Task Lifecycle
- Centralized Runtime Execution
- In-memory Context Interface
- Configuration Management
- Legacy Execution Adapter
- Ollama / Qwen3 0.6B Intelligence
- WHOIS Lookup
- Network Scanner
- CLI Interface
- Future REST API Support

---

# Project Structure

```text
app/
├── core/
│   ├── models/
│   ├── runtime/
│   └── ...
├── infrastructure/
│   └── config/
├── engines/
├── shared/
└── main.py
tools/
├── scanner.py
└── whois.py
```

---

# Technology Stack

### Current

- Python 3.12+
- Pydantic
- Pydantic Settings
- python-dotenv
- python-whois
- Ollama (external local service)

### Planned

- OpenAI APIs
- Hugging Face Transformers
- PyTorch
- TensorFlow
- OpenCV
- MediaPipe
- Ultralytics YOLO

---

# Development Roadmap

## Phase 1 - Foundation

- ✅ Modular Architecture
- ✅ Configuration
- ✅ Logging
- ✅ Event System

---

## Phase 2 - Runtime

- ✅ Request, task, and execution result models
- ✅ Synchronous core runtime and task lifecycle
- ✅ In-memory context interface
- ✅ Legacy command execution adapter
- ✅ Capability registry (discovery only)
- ⬜ Secure tool executor and permission policy

---

## Phase 3 - Intelligence

- 🚧 Planning Engine
- 🚧 Reasoning Engine
- 🚧 Memory Engine

---

## Phase 4 - AI Expansion

- ✅ Local LLM Support (Ollama / Qwen3 0.6B)
- ⬜ Multi-Agent Collaboration
- ⬜ Persistent Memory
- ⬜ Autonomous Planning

---

## Phase 5 - Perception

- ⬜ Computer Vision
- ⬜ Voice Processing
- ⬜ Sensor Integration

---

## Phase 6 - Hardware

- ⬜ Robotics
- ⬜ Embedded Systems
- ⬜ Smart Glasses
- ⬜ Tactical Platform

---

# Philosophy

EDITH is based on the idea that intelligence is not a single model but a collection of specialized systems working together.

Planning, reasoning, execution, memory, and perception remain independent modules that communicate through well-defined interfaces, making the platform scalable, maintainable, and extensible.

---

# Future Hardware Integration

Planned hardware capabilities include:

- Cameras
- Microphones
- Speakers
- GPS
- IMU
- LiDAR
- Robotic Arms
- Drones
- Smart Glasses
- Embedded Systems

---

# Contributing

Contributions are welcome.

The objective is to create a modular AI operating system where new capabilities can be integrated with minimal changes to the existing architecture.

---

# License

This project is licensed under the MIT License.