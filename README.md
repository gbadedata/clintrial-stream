<div align="center">

# ClinTrial-Stream

**Clinical trial event streaming on AWS**

A data engineering project that streams adverse events, enrolment changes and lab results from clinical trial sites into AWS Kinesis, validating every event against regulatory conventions at the boundary. The producer side is built and runs against a live, encrypted Kinesis stream; the consumer, state store and API are designed (see the ADRs) and are the next phases.

[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](https://www.python.org/downloads/release/python-3120/)
[![Code style: ruff](https://img.shields.io/badge/lint-ruff-261230.svg)](https://github.com/astral-sh/ruff)
[![Type checked: mypy](https://img.shields.io/badge/type%20checker-mypy%20strict-2A6DB2.svg)](https://mypy-lang.org/)
[![Infrastructure: Terraform](https://img.shields.io/badge/IaC-Terraform-7B42BC.svg)](https://www.terraform.io/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[Status](#status) ·
[Architecture](#architecture) ·
[Demo](#demo) ·
[Quickstart](#quickstart) ·
[ADRs](docs/adr/)

</div>

---

## Status

| Part | State | What exists |
|---|---|---|
| Domain model and validation | **Built** | Pydantic v2 event models with ICH E2B(R3)-style rules, CTCAE grades, ULID event IDs and a synthetic event generator |
| Producer | **Built** | Batched `PutRecords` (up to 500 records per call), retries on partial failure with exponential backoff and jitter, partitioning by `patient_id` |
| Kinesis stream | **Built** | 2 shards, 24-hour retention, KMS encryption, shard-level metrics; the demo ran against the live stream |
| IAM | **Built** | Least-privilege producer and consumer policies |
| Alarms | **Built** | CloudWatch alarms on iterator age and on read and write throughput exceeded, sent to an SNS email topic |
| Observability | **Built** | Structured JSON logs with correlation IDs; CloudWatch metrics through the Embedded Metric Format |
| Tests | **Built** | 71 unit tests, 92% coverage (the build fails below 70%); strict mypy |
| Hot consumer (Lambda) | Planned | Idempotent processing, dead-letter routing for repeated validation failures |
| State store (DynamoDB) | Planned | Single-table design ([ADR-002](docs/adr/002-dynamodb-single-table.md)) |
| Cold path (Firehose to S3) | Planned | Immutable archive of raw events |
| Read API (Flask + Cognito) | Planned | REST endpoints with JWT auth ([ADR-003](docs/adr/003-flask-over-fastapi.md), [ADR-005](docs/adr/005-cognito-for-auth.md)) |
| GitHub Actions CI and deploy | Planned | Lint, type-check and tests run locally through `make ci` and pre-commit for now |

## What this is

Trial sites emit events continuously: a patient enrols, an adverse event is reported, lab results arrive. The platform is designed so that these events are:

1. **Ingested at scale** from many sites concurrently (built: producer and stream)
2. **Validated against domain rules** - a serious adverse event must declare a seriousness criterion, resolution dates can't precede onset dates, grade-5 events must have a fatal outcome (built)
3. **Made queryable** - fast reads of current state for a dashboard, and analytical queries over the archive (planned)
4. **Observable end to end** - every event traceable by correlation ID, with CloudWatch metrics on throughput, latency and quality (built for the producer)

The models follow real biotech conventions: **ICH E2B(R3)** for adverse-event reporting, **CTCAE v5.0** for severity grading, **MedDRA**-style preferred terms, **CDISC SDTM** domain conventions for enrolment and lab data, and **ClinicalTrials.gov** identifiers for studies. All events are synthetic.

## Architecture

```text
 BUILT                                     PLANNED
┌──────────────┐     ┌──────────────┐     ┌──────────────────┐
│  Trial site  │────▶│   Kinesis    │────▶│  Hot consumer    │──▶ DynamoDB
│   producer   │     │  (2 shards,  │     │  (Lambda)        │   (state)
│              │     │   KMS)       │     └──────────────────┘
└──────────────┘     └──────┬───────┘
                            │              PLANNED
                            ▼
                     ┌──────────────┐     ┌──────────────────┐
                     │   Firehose   │────▶│   S3 audit       │
                     │  (cold path) │     │   (immutable)    │
                     └──────────────┘     └──────────────────┘

 PLANNED
┌──────────────┐     ┌──────────────┐     ┌──────────────────┐
│   Cognito    │────▶│  Flask API   │◀────│   DynamoDB       │
│  (JWT auth)  │     │  (read side) │     │   (queries)      │
└──────────────┘     └──────────────┘     └──────────────────┘
```

The target is a hot path for real-time queries and a cold path for audit and analytics. Today the producer, the stream, its IAM policies and its alarms exist; everything to the right of the stream is designed but not yet built.

### Layer by layer

| Layer | Component | Purpose | State |
|---|---|---|---|
| **Validation** | Pydantic v2 | Rejects malformed events at the boundary with structured errors | Built |
| **Ingestion** | Kinesis Data Streams | Buffers events, allows several consumers, 24-hour replay | Built |
| **Hot processing** | AWS Lambda | Updates patient state, raises alarms on severe adverse events | Planned |
| **State store** | DynamoDB (single-table) | Fast reads of current patient, study and event state | Planned |
| **Cold path** | Firehose to S3 | Immutable archive of every raw event | Planned |
| **API** | Flask + Flask-RESTful | REST endpoints for trial coordinators | Planned |
| **Auth** | AWS Cognito | JWT issuance and verification | Planned |
| **Observability** | CloudWatch logs, metrics and alarms | Structured logs with correlation IDs; stream health alarms | Built for the producer and stream |
| **Infrastructure** | Terraform | Stream, IAM and alarms as code, with remote state in S3 | Built |

See [`docs/adr/`](docs/adr/) for the reasoning behind each decision, including the planned components.

## Demo

The producer streams synthetic clinical trial events at a configurable rate to the live Kinesis stream. A 100-event run at 10 events per second:

```bash
python -m clintrial.producer.cli --total 100 --rate 10 --console-logs
```

![Producer run output](assets/screenshots/02-producer-run.png)

Each batch is sent with `PutRecords` (up to 500 records per AWS API call), with tenacity-driven retries on partial failure. Events are partitioned by `patient_id`, so a patient's history stays in one shard and keeps its order.

### Round trip through the stream

Reading an event back from Kinesis confirms the producer side works end to end: domain model → Pydantic JSON → `PutRecords` → Kinesis (KMS-encrypted) → `GetRecords` → base64 decode → the original event.

![Roundtripped event](assets/screenshots/03-event-roundtrip.png)

The decoded event is a regulator-shaped adverse event report:

- `event_id` is a sortable ULID
- `correlation_id` traces the request across logs
- `study_id` follows the ClinicalTrials.gov format (`NCT........`)
- `severity` is a CTCAE v5.0 grade
- `preferred_term` is a MedDRA-style adverse event name
- Timestamps are ISO-8601 in UTC
- `outcome` follows ICH E2B(R3) reporting conventions
- Validators ensure `resolution_date >= onset_date`, serious events declare a criterion, and grade-5 events have `outcome=fatal`

See [docs/runbooks/producer-demo.md](docs/runbooks/producer-demo.md) for the full runbook, including verification queries and CloudWatch metric extraction.

## Quickstart

Tested on Ubuntu 24.04 (WSL2) with Python 3.12, Terraform 1.9+ and AWS CLI v2.

### 1. Prerequisites

```bash
python3 --version       # 3.12+
terraform --version     # 1.9+
aws --version           # 2.x
make --version          # 4.x
```

### 2. Configure AWS

```bash
# Use a dedicated IAM user for this project, never root credentials
aws configure --profile clintrial
# Default region: eu-west-2

export AWS_PROFILE=clintrial
aws sts get-caller-identity   # verify
```

### 3. Clone and set up

```bash
git clone https://github.com/gbadedata/clintrial-stream.git
cd clintrial-stream
cp .env.example .env
make setup                    # venv, dependencies, pre-commit hooks
source .venv/bin/activate
```

### 4. Provision infrastructure

```bash
./scripts/bootstrap-terraform-backend.sh   # one-time: versioned, encrypted S3 bucket for Terraform state
make tf-init
make tf-plan
make tf-apply
```

This provisions one KMS-encrypted Kinesis stream (2 shards), producer and consumer IAM policies, CloudWatch alarms (iterator age, read and write throughput exceeded) and an SNS topic for alarm emails.

### 5. Run the producer

```bash
make producer EVENTS=1000 RATE=50
```

Then follow [the runbook](docs/runbooks/producer-demo.md) to check the stream and read events back.

### 6. Tear down

```bash
make tf-destroy
make cost        # current month's spend by service
```

## Features

### Built

- **Pydantic v2 domain models** - every event validated at the boundary; malformed payloads rejected with structured errors
- **Regulatory conventions** - ICH E2B(R3) fields and seriousness criteria, CTCAE v5.0 grades, ClinicalTrials.gov study IDs
- **Batched producer** - `PutRecords` in batches of up to 500, with exponential backoff and jitter on throttling and partial failure
- **Ordering by patient** - deterministic partition keys on `patient_id`
- **Encrypted stream** - Kinesis server-side encryption with KMS, 24-hour retention, shard-level metrics
- **Stream health alarms** - iterator age and throughput-exceeded alarms, wired to SNS
- **Least-privilege IAM** - separate producer and consumer policies
- **Structured logging and EMF metrics** - JSON logs with correlation IDs; per-batch records, latency and success rate as CloudWatch metrics
- **Terraform** - reusable `kinesis-stream` module, a `dev` environment, remote state in a versioned, encrypted S3 bucket
- **Quality checks** - 71 unit tests (92% coverage, 70% minimum), strict mypy, and pre-commit hooks for ruff, detect-secrets, gitleaks, terraform fmt/validate/tflint, markdownlint, shellcheck and conventional commits

### Planned

- **Idempotent Lambda consumer** - safe to replay from any point in the 24-hour window
- **Dead-letter handling** - events that fail validation three times routed to a quarantine S3 prefix with the reason
- **DynamoDB single-table state store**
- **Firehose archive to S3**
- **Flask read API** - OpenAPI spec, pagination, Cognito JWT auth, health and readiness endpoints
- **GitHub Actions** - lint, type-check and tests on every push; deploy on merge to `main`
- **End-to-end demo runner** (`make demo`)

## Tech stack

| Layer | Choice | State |
|---|---|---|
| **Language** | Python 3.12 | Built |
| **Validation** | Pydantic v2 | Built |
| **AWS SDK** | boto3 + botocore | Built |
| **Streaming** | AWS Kinesis | Built |
| **Retries** | tenacity | Built |
| **IaC** | Terraform 1.9 | Built |
| **Linter / formatter** | Ruff | Built |
| **Type checker** | mypy (strict) | Built |
| **Tests** | pytest + pytest-cov | Built |
| **State store** | DynamoDB | Planned |
| **Web framework** | Flask + Flask-RESTful | Planned |
| **Auth** | AWS Cognito | Planned |
| **CI/CD** | GitHub Actions | Planned |

## Project structure

```text
clintrial-stream/
├── docs/
│   ├── adr/                    # Architecture Decision Records (built and planned parts)
│   └── runbooks/               # Producer demo runbook
├── infra/
│   └── terraform/
│       ├── modules/
│       │   └── kinesis-stream/ # Stream, IAM policies, alarms
│       └── environments/
│           └── dev/            # Wires the module together, SNS alarm topic, S3 state backend
├── src/
│   └── clintrial/
│       ├── domain/             # Pydantic models, E2B(R3)-style validation, synthetic data
│       ├── observability/      # Structured logging, EMF metrics
│       └── producer/           # Event generator, Kinesis client, CLI
├── tests/
│   └── unit/                   # 71 tests, no AWS or network needed
├── scripts/
│   └── bootstrap-terraform-backend.sh
├── assets/screenshots/         # Demo screenshots
├── Makefile                    # Project commands
└── pyproject.toml              # Dependencies, ruff, mypy, pytest
```

Planned packages: `consumer/` (Lambda), `persistence/` (DynamoDB), `api/` (Flask) and `auth/` (Cognito).

## Development

```bash
make help            # show all available commands
make setup           # create venv, install deps, install pre-commit hooks
make fmt             # format code with ruff
make lint            # run ruff linter
make typecheck       # run mypy strict
make test            # run all tests with coverage
make pre-commit      # run all pre-commit hooks against every file
make ci              # lint + typecheck + test
make cost            # current month AWS costs by service
```

### Adding a new feature

1. Branch off `main`: `git checkout -b feat/your-feature`
2. Write failing tests first (`tests/unit/...`)
3. Implement the feature in `src/clintrial/...`
4. Run `make ci` until green
5. Commit using [Conventional Commits](https://www.conventionalcommits.org/), for example `feat(consumer): add idempotent Lambda handler`
6. Open a PR against `main`

## Architecture decision records

Each ADR records one decision, the alternatives considered and the reasoning. ADRs 002 to 005 cover parts that are designed but not yet built.

| ID | Title |
|---|---|
| [ADR-001](docs/adr/001-kinesis-over-sqs.md) | Why Kinesis Data Streams over SQS |
| [ADR-002](docs/adr/002-dynamodb-single-table.md) | DynamoDB single-table design |
| [ADR-003](docs/adr/003-flask-over-fastapi.md) | Flask over FastAPI for this project |
| [ADR-004](docs/adr/004-lambda-over-fargate.md) | Lambda over Fargate for the consumer |
| [ADR-005](docs/adr/005-cognito-for-auth.md) | Cognito for OAuth2/JWT auth |
| [ADR-006](docs/adr/006-multi-cloud-portability.md) | Designed for AWS+GCP portability |

## Why I built this

I built ClinTrial-Stream because I wanted a project where the architecture had to take regulated-industry constraints seriously. Clinical trial data is interesting precisely because the rules are non-negotiable: an adverse event has a specific shape, a fatal outcome has a specific reporting cascade, and a missing field on a record can stall a regulatory submission. That makes it a good forcing function for thinking about validation, idempotency, ordering and audit.

Streaming systems also get talked about more than they get built. There's a real gap between "I know what Kinesis is" and "I have shipped a producer that batches `PutRecords` correctly, retries on partial failures, partitions by an entity key to preserve ordering, and emits CloudWatch metrics through EMF." The producer side of this project closes that gap for me; the consumer and read side are next.

Issues, questions or improvements: [open an issue](https://github.com/gbadedata/clintrial-stream/issues) or send a pull request.

## License

[MIT](LICENSE)
