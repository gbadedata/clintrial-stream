<div align="center">

# ClinTrial-Stream

**Clinical trial event streaming on AWS**

A data engineering project that streams adverse events, enrolment changes and lab results from clinical trial sites through AWS Kinesis into a DynamoDB state store, validating every event against regulatory conventions on the way in. The producer runs against a live, encrypted Kinesis stream; the consumer is built, tested and packaged, with its infrastructure in Terraform; the read API is next.

[![CI](https://github.com/gbadedata/clintrial-stream/actions/workflows/ci.yml/badge.svg)](https://github.com/gbadedata/clintrial-stream/actions/workflows/ci.yml)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](https://www.python.org/downloads/release/python-3120/)
[![Code style: ruff](https://img.shields.io/badge/lint-ruff-261230.svg)](https://github.com/astral-sh/ruff)
[![Type checked: mypy](https://img.shields.io/badge/type%20checker-mypy%20strict-2A6DB2.svg)](https://mypy-lang.org/)
[![Infrastructure: Terraform](https://img.shields.io/badge/IaC-Terraform-7B42BC.svg)](https://www.terraform.io/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[Status](#status) ·
[Architecture](#architecture) ·
[How the consumer handles failure](#how-the-consumer-handles-failure) ·
[Demo](#demo) ·
[Quickstart](#quickstart) ·
[ADRs](docs/adr/)

</div>

---

## Status

| Part | State | What exists |
|---|---|---|
| Domain model and validation | **Built** | Pydantic v2 event models with ICH E2B(R3)-style rules, CTCAE grades, ULID event IDs and a synthetic event generator |
| Producer | **Built, run live** | Batched `PutRecords` (up to 500 records per call), retries on partial failure with exponential backoff and jitter, partitioning by `patient_id` |
| Kinesis stream | **Built, run live** | 2 shards, 24-hour retention, KMS encryption, shard-level metrics, alarms on iterator age and throttling |
| Consumer (Lambda) | **Built and tested** | Idempotent processing, S3 quarantine for invalid records, partial batch failures, retry limit and SQS dead-letter queue, EMF metrics |
| State store (DynamoDB) | **Built and tested** | Single-table design ([ADR-002](docs/adr/002-dynamodb-single-table.md)): event, patient and study timelines, patient profile |
| Consumer infrastructure | **Built, not yet applied** | Terraform for the table, function, event source mapping, quarantine bucket, DLQ and alarms; validated in CI |
| CI | **Built** | GitHub Actions: ruff, strict mypy, 94 tests with a 70% coverage gate (currently 95%), Lambda packaging, `terraform fmt` and `validate` |
| Cold path (Firehose to S3) | Planned | Immutable archive of raw events |
| Read API (Flask + Cognito) | Planned | REST endpoints with JWT auth ([ADR-003](docs/adr/003-flask-over-fastapi.md), [ADR-005](docs/adr/005-cognito-for-auth.md)) |
| Automated deploy | Planned | Deployment is `make tf-apply` for now |

"Tested" for the consumer means unit tests against moto's DynamoDB and S3, plus a smoke test of the built zip on Python 3.12 with only the zip's own dependencies. The consumer has not yet run in AWS.

## What this is

Trial sites emit events continuously: a patient enrols, an adverse event is reported, lab results arrive. The platform makes sure those events are:

1. **Ingested at scale** from many sites at once (producer and stream)
2. **Validated against domain rules** - a serious adverse event must declare a seriousness criterion, resolution dates can't precede onset dates, grade-5 events must have a fatal outcome
3. **Stored exactly once** - replays and retries never double count, and invalid records are kept for inspection rather than dropped
4. **Queryable by patient and study** - newest-first timelines and a running patient profile in DynamoDB (the read API is planned)
5. **Observable end to end** - correlation IDs in every log line, CloudWatch metrics from the producer and consumer, and alarms on the things that go wrong

The models follow real biotech conventions: **ICH E2B(R3)** for adverse-event reporting, **CTCAE v5.0** for severity grading, **MedDRA**-style preferred terms, **CDISC SDTM** domain conventions for enrolment and lab data, and **ClinicalTrials.gov** identifiers for studies. All events are synthetic.

## Architecture

```text
┌──────────────┐     ┌──────────────┐     ┌──────────────────┐     ┌──────────────────┐
│  Trial site  │────▶│   Kinesis    │────▶│  Consumer        │────▶│  DynamoDB        │
│   producer   │     │  (2 shards,  │     │  (Lambda)        │     │  single table    │
│              │     │   KMS)       │     └───┬─────────┬────┘     └──────────────────┘
└──────────────┘     └──────┬───────┘         │         │
                            │                 ▼         ▼
                            │         S3 quarantine   SQS DLQ
                            │         (invalid        (batches that
                            │          records)        exhausted retries)
                            ▼
                     ┌──────────────┐     ┌──────────────────┐
           PLANNED   │   Firehose   │────▶│   S3 audit       │
                     │  (cold path) │     │   (immutable)    │
                     └──────────────┘     └──────────────────┘

           PLANNED   Cognito (JWT) ──▶ Flask read API ◀── DynamoDB
```

### Layer by layer

| Layer | Component | Purpose | State |
|---|---|---|---|
| **Validation** | Pydantic v2 | Rejects malformed events at the boundary with structured errors | Built |
| **Ingestion** | Kinesis Data Streams | Buffers events, allows several consumers, 24-hour replay | Built, run live |
| **Processing** | AWS Lambda | Validates, stores exactly once, quarantines what can't be processed | Built and tested |
| **State store** | DynamoDB (single-table) | Event, patient and study timelines; patient profile | Built and tested |
| **Failure handling** | S3 quarantine, SQS DLQ | Nothing is dropped silently | Built and tested |
| **Cold path** | Firehose to S3 | Immutable archive of every raw event | Planned |
| **API** | Flask + Cognito | REST endpoints for trial coordinators | Planned |
| **Observability** | CloudWatch logs, EMF metrics, alarms | Structured logs with correlation IDs; alarms on lag, throttling, errors, DLQ and quarantine | Built |
| **Infrastructure** | Terraform | Every resource as code, remote state in S3 | Built |

See [`docs/adr/`](docs/adr/) for the reasoning behind each decision.

## How the consumer handles failure

The consumer ([`src/clintrial/consumer`](src/clintrial/consumer)) treats three kinds of record differently:

| Record | What happens | Why |
|---|---|---|
| Valid | Stored in one DynamoDB transaction; a replay of the same event is skipped | Lambda retries and stream replays are normal, so writes must be idempotent |
| Invalid (bad base64, bad JSON, fails domain validation) | Written to `s3://…/quarantine/` with the reason and the original bytes; the batch carries on | It would fail on every retry and block its shard |
| Transient failure (throttling, S3 down) | Processing stops and the record's sequence number goes in `batchItemFailures` | Lambda retries from that record, so per-shard order holds and nothing after it is skipped |

The event source mapping adds bisect-on-error, a retry limit and an SQS on-failure destination, so a batch that keeps failing ends up in the dead-letter queue and raises an alarm instead of blocking the shard.

Inside DynamoDB ([ADR-002 implementation notes](docs/adr/002-dynamodb-single-table.md#implementation-notes)):

- The canonical event, the patient and study timeline items and the profile counters are written in one `TransactWriteItems`, guarded by `attribute_not_exists(PK)`. A duplicate cancels the whole transaction, so counters never double count.
- Order-sensitive state (latest enrolment status, worst adverse-event grade) only moves forward in clinical time, so an older event arriving late can't roll it back.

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
cp .env.example .env          # then put your AWS account ID in QUARANTINE_BUCKET
make setup                    # venv, dependencies, pre-commit hooks
source .venv/bin/activate
make ci                       # lint, type-check and the full test suite; no AWS needed
```

### 4. Provision infrastructure

```bash
./scripts/bootstrap-terraform-backend.sh   # one-time: versioned, encrypted S3 bucket for Terraform state
make tf-init
make tf-plan     # builds the Lambda zip first
make tf-apply
```

This provisions:

- a KMS-encrypted Kinesis stream (2 shards) with producer and consumer IAM policies
- the DynamoDB state table (on-demand, encrypted, point-in-time recovery)
- the consumer Lambda with its execution role, Kinesis event source mapping, quarantine bucket and dead-letter queue
- CloudWatch alarms for iterator age, throttling, Lambda errors, DLQ messages and quarantined records, sent to an SNS email topic

### 5. Run the producer

```bash
make producer EVENTS=1000 RATE=50
```

Then follow [the runbook](docs/runbooks/producer-demo.md) to check the stream. Once the consumer is deployed, the events land in the `clintrial-stream-dev-state` table.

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
- **Idempotent consumer** - exactly-once effects in DynamoDB through a guarded transaction; safe to replay from any point in the retention window
- **Quarantine, not data loss** - invalid records go to S3 with the reason and original bytes; batches that exhaust retries go to an SQS DLQ
- **Single-table state store** - event, patient-timeline, study-timeline and patient-profile items; forward-only status and worst-grade tracking
- **Alarms** - iterator age, stream and table throttling, Lambda errors, DLQ messages and quarantined records, all to SNS
- **Least-privilege IAM** - separate producer and consumer stream policies; the Lambda role can only write the items, objects and messages it needs
- **Structured logging and EMF metrics** - JSON logs with correlation IDs; producer and consumer metrics through the Embedded Metric Format
- **Reproducible Lambda package** - `make lambda-package` builds Linux x86_64 wheels for Python 3.12 from a pinned requirements file
- **Terraform** - reusable `kinesis-stream`, `dynamodb-table` and `lambda-consumer` modules, a `dev` environment, remote state in a versioned, encrypted S3 bucket
- **Quality checks** - GitHub Actions on every push and pull request; 94 tests (95% coverage, 70% minimum), strict mypy, and pre-commit hooks for ruff, detect-secrets, gitleaks, terraform fmt/validate/tflint, markdownlint, shellcheck and conventional commits

### Planned

- **Firehose archive to S3** for the cold path
- **Flask read API** - OpenAPI spec, pagination, Cognito JWT auth, health and readiness endpoints
- **Deploy on merge** to `main`
- **End-to-end demo runner** (`make demo`)

## Tech stack

| Layer | Choice | State |
|---|---|---|
| **Language** | Python 3.12 | Built |
| **Validation** | Pydantic v2 | Built |
| **AWS SDK** | boto3 + botocore | Built |
| **Streaming** | AWS Kinesis | Built |
| **Processing** | AWS Lambda | Built |
| **State store** | DynamoDB | Built |
| **Retries** | tenacity | Built |
| **IaC** | Terraform 1.9 | Built |
| **Linter / formatter** | Ruff | Built |
| **Type checker** | mypy (strict) | Built |
| **Tests** | pytest, pytest-cov, moto | Built |
| **CI** | GitHub Actions | Built |
| **Web framework** | Flask + Flask-RESTful | Planned |
| **Auth** | AWS Cognito | Planned |

## Project structure

```text
clintrial-stream/
├── .github/workflows/ci.yml    # Lint, type-check, test, package, terraform fmt/validate
├── docs/
│   ├── adr/                    # Architecture Decision Records
│   └── runbooks/               # Producer demo runbook
├── infra/
│   ├── lambda/                 # Consumer runtime requirements
│   └── terraform/
│       ├── modules/
│       │   ├── kinesis-stream/ # Stream, IAM policies, alarms
│       │   ├── dynamodb-table/ # Single-table state store, throttling alarm
│       │   └── lambda-consumer/# Function, event source mapping, quarantine, DLQ, alarms
│       └── environments/
│           └── dev/            # Wires the modules together, SNS alarm topic, S3 state backend
├── src/
│   └── clintrial/
│       ├── domain/             # Pydantic models, E2B(R3)-style validation, synthetic data
│       ├── producer/           # Event generator, Kinesis client, CLI
│       ├── consumer/           # Lambda handler, batch processor, S3 quarantine
│       ├── persistence/        # DynamoDB single-table repository
│       └── observability/      # Structured logging, EMF metrics
├── tests/
│   └── unit/                   # 94 tests; AWS faked with moto, no network needed
├── scripts/
│   └── bootstrap-terraform-backend.sh
├── assets/screenshots/         # Demo screenshots
├── Makefile                    # Project commands
└── pyproject.toml              # Dependencies, ruff, mypy, pytest
```

Planned packages: `api/` (Flask) and `auth/` (Cognito).

## Development

```bash
make help            # show all available commands
make setup           # create venv, install deps, install pre-commit hooks
make fmt             # format code with ruff
make lint            # run ruff linter
make typecheck       # run mypy strict
make test            # run all tests with coverage
make lambda-package  # build build/consumer-lambda.zip
make pre-commit      # run all pre-commit hooks against every file
make ci              # lint + typecheck + test
make cost            # current month AWS costs by service
```

### Adding a new feature

1. Branch off `main`: `git checkout -b feat/your-feature`
2. Write failing tests first (`tests/unit/...`)
3. Implement the feature in `src/clintrial/...`
4. Run `make ci` until green
5. Commit using [Conventional Commits](https://www.conventionalcommits.org/), for example `feat(api): add /patients/{id}/events endpoint`
6. Open a PR against `main`; CI runs on it

## Architecture decision records

Each ADR records one decision, the alternatives considered and the reasoning. ADR-003 and ADR-005 cover the read API, which is designed but not yet built.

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

Streaming systems also get talked about more than they get built. There's a real gap between knowing what Kinesis is and building a producer that batches `PutRecords` correctly, retries partial failures and partitions by an entity key to keep order, and a consumer that stores each event exactly once, keeps order on retry and never silently drops a bad record. This project is how I'm closing that gap; deploying the consumer and building the read side are next.

Issues, questions or improvements: [open an issue](https://github.com/gbadedata/clintrial-stream/issues) or send a pull request.

## License

[MIT](LICENSE)
