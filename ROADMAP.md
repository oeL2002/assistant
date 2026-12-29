# Roadmap: an agent-independent personal platform

## Vision

Evolve the assistant from a single AI runtime with embedded application tools
into a personal backend that owns its durable state and domain logic. AI
agents are interchangeable clients that reason over that state, coordinate
work, and propose or carry out authorized actions.

The backend should remain useful when no AI agent is connected. A change of
model, vendor, agent SDK, or user interface should not require moving personal
data or rewriting calendar, task, memory, or tracking functionality.

This is a directional roadmap, not a commitment to a release date, a specific
database beyond the current implementation, or a particular AI provider.
Features below are proposals unless explicitly described as existing.

## Architectural principles

- **Agent independence.** Domain models, validation, persistence, recurrence
  calculations, and other deterministic operations must not depend on an
  agent SDK or model provider.
- **Protocol independence.** HTTP, MCP, and web interfaces are adapters around
  application services, rather than the implementation of those services.
- **One authoritative state.** Keep personal data and domain invariants in the
  self-hosted backend. Avoid duplicate, independently writable sources of truth.
- **Modular monolith first.** Establish clear domain boundaries within one
  application. Split deployment units only where isolation, ownership, or
  operational requirements justify it.
- **Explicit trust boundaries.** Authenticate callers, authorize narrow
  capabilities, separate read and write permissions, and require approval
  for sensitive or irreversible operations. Treat retrieved text and external
  content as untrusted data, never as agent instructions.
- **Reproducibility and portability.** Preserve declarative configuration,
  versioned schemas, tested migrations, backups, restore procedures, and
  documented interfaces.
- **Deterministic by default.** Use conventional software for rules, scheduling,
  validation, and workflows where possible. Use AI when reasoning or
  interpretation adds real value.

Conceptually:

```text
   AI agents / coding agents / web or CLI clients
                         |
             MCP / HTTP / UI adapters
                         |
          authentication and authorization
                         |
                 application services
       calendar | tasks | tracking | memories | ...
                         |
              storage / domain event log
                         |
              deterministic workflows
```

## Horizon 1: Agent-independent personal services

**Priority: current foundation.**

Extract the existing domain functionality from the agent-specific tool layer,
without gratuitously rewriting working implementations.

- Calendar and recurrence management, including occurrence overrides.
- Tasks and project-related to-dos.
- Gym tracking, exercises, workout plans, and activity logs.
- Structured memories.
- Reminders and deterministic scheduled jobs.
- Narrow, explicitly authorized access to personal documents and files.
- Controlled handling of existing external integrations, with separate
  authorization for actions such as sending messages or invitations.

Provide a stable, versioned HTTP API and optional MCP adapters with documented
schemas (preferably an OpenAPI contract for HTTP). Share authorization, input
validation, error conventions, time-zone handling, pagination, audit logging,
and idempotency for retryable mutations across domains.

Keep the existing assistant operational while the new interfaces are tested.
Use a disposable database for migration and mutation tests, preserve existing
calendar publication and recurrence behavior, and retire the old runtime only
after functional parity and verified backup/restore. Independent domain
extraction can proceed in parallel once shared interfaces are agreed.

**Milestone:** at least two independent clients can operate on the same
authorized services without duplicating domain logic or authoritative data.

## Horizon 2: Shared agent infrastructure

### Agent authorization and governance

Assign separate identities and scoped permissions to clients and agents.
Support service-specific, read/write, and task-specific grants; expiring
credentials; explicit approval for sensitive actions; revocation; and a
redacted audit log. Enforce policies at the backend, not only in prompts or
one provider's permission settings.

A small policy model and testable permission matrix are preferable to an
unnecessarily complex authorization engine.

### Persistent agent work management

Maintain a durable registry for human and agent work that survives individual
chat sessions and provider changes.

A task or work order should be able to represent:

- Objective, requirements, constraints, and acceptance criteria.
- References to repositories, documents, projects, and related work.
- Assigned executor, dependencies, status, checkpoints, and deliverables.
- Decisions, assumptions, outstanding questions, and approval requests.
- Execution history and enough context for another executor to resume.

Keep execution separate from the task registry: a provider-specific adapter can
start work when supported, but the registry remains useful even if an agent
cannot be launched automatically. Support explicit handoffs and prevent
duplicate execution with stable identifiers and leases or equivalent controls.

### Universal personal inbox

Provide a single ingestion model for documents, notes, ideas, links, audio,
images, messages, and other incoming items. Preserve the original material
alongside provenance and stable identifiers; allow classification, tagging,
routing into projects, summarization, and conversion into actionable tasks.

Use explicit ingestion permissions, file size/type limits, and a review queue
for consequential actions proposed by AI. Never let an ingested message or
document grant itself permissions.

**Milestone:** work can be created, delegated, paused, transferred, reviewed,
and resumed across sessions without relying on a single chat history.

## Horizon 3: Personal semantic layer

### Structured long-term memory

Evolve free-form memory into a hybrid model with structured facts, observations,
preferences, and decisions, while retaining free text for context.

Represent provenance, observed and effective dates, confidence where
appropriate, and links to supporting items. Distinguish user-confirmed facts
from model-generated inferences. Support correction, expiry, deletion,
contradictions, and user control over what is surfaced to an agent.

### Personal knowledge graph

Maintain entities and typed relationships describing projects, commitments,
people, organizations, skills, interests, documents, tasks, and other relevant
concepts. Use stable identifiers and explicit semantics so that multiple
applications and agents can query the same conceptual model.

Example queries:

- Which open commitments depend on this project?
- Which documents and prior decisions support the next step?
- Which skills and completed projects are relevant to a new opportunity?
- What obligations or contacts are associated with an upcoming event?

Start with a pragmatic relational representation if sufficient. Introduce a
dedicated graph store only when measured query or modeling needs justify it.

### Document and semantic search

Combine structured queries with full-text and semantic retrieval across
authorized documents, notes, and memories. Return source references and
relevant evidence so an agent can distinguish retrieved facts from its own
interpretation. Semantic/vector indexes should be rebuildable derived state,
not the only copy of authoritative records.

Apply access controls before retrieval and keep private or sensitive content
out of incompatible external runtimes.

**Milestone:** an agent can assemble a relevant, attributable project context
through documented queries instead of accumulating an opaque conversation
history.

## Horizon 4: Event-driven workflows

Provide a persistent stream of versioned domain events, for example:

```text
calendar.event.created
calendar.event.updated
task.deadline.approaching
project.status.changed
document.received
workout.completed
```

A transactional outbox or equivalent reliable publication mechanism can keep
domain updates and emitted events consistent. Begin with a small in-process
dispatcher and a durable queue if sufficient; do not introduce a message
broker before there is a need.

Build deterministic subscribers for derived state, notifications, scheduling,
and cross-service rules. Add AI-assisted interpretation when useful, with
explicit authorization and provider-specific execution adapters.

For example, a calendar change can deterministically update available time and
then create a reviewable task for an agent to suggest a revised plan.

Provide replay, retry policies, idempotency, loop prevention, observability,
and an approval boundary for actions affecting other people or systems.

**Milestone:** several services can react to the same domain event without
being tightly coupled to each other or requiring an always-running LLM.

## Horizon 5: Personal intelligence and analytics

Use consistent, longitudinal records from the services for analysis across
projects, calendar allocation, study and work effort, activity, and other
opted-in domains.

- Export documented, machine-readable datasets for SQL, Python, R, and other
  analytical tools.
- Provide first-class metrics, definitions, time windows, and uncertainty
  rather than relying on unverified model-generated summaries.
- Add project dashboards, retrospective review, and progress tracking.
- Enable context-aware planning and proactive suggestions through the same
  authorization and task infrastructure.
- Keep sensitive domains separately scoped; avoid collecting or exposing
  unnecessary data.

Experimental ideas include scenario planning over structured personal
constraints, scheduling alternatives, and long-run trade-offs. Treat such
models as decision-support simulations with explicit assumptions, not
accurate predictions of a person or autonomous decision-makers.

## Prioritization

| Initiative | Priority | Dependency |
| --- | --- | --- |
| Agent-independent application services | Now | Existing domain logic |
| Shared API, scoped authorization, auditing | Now | Service boundary |
| Persistent agent tasks and handoffs | Next | Stable service API and authorization |
| Universal inbox and source provenance | Next | Storage and authorization |
| Structured memories and project entities | Next | Shared storage conventions |
| Knowledge graph and document retrieval | Later | Structured entities and ingestion |
| Durable events and cross-service workflows | Later | Reliable domain mutations |
| Personal analytics and scenario planning | Later / experimental | Consistent longitudinal data |

Prioritize small vertical slices with useful, testable interfaces over building
a generic platform in advance of demonstrated needs. In particular, the
personal semantic layer and durable agent work management are high-value
follow-on directions after the existing application services are extracted.
