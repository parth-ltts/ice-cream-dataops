# Ice Cream DataOps

Cognite Data Fusion (CDF) bootcamp project demonstrating how to ingest,
organize, contextualize, and use industrial data with Cognite Toolkit.

## What this project does

The project contains two practical use cases:

- **Ice Cream Factory API ingestion:** retrieve factory asset and time-series
  metadata, store source asset rows in CDF Raw, build an asset hierarchy, link
  time series to their assets, and ingest datapoints.
- **Overall Equipment Effectiveness (OEE):** calculate off-spec count,
  quality, performance, availability, and OEE from factory time series, then
  write the results back to CDF.

The goal is to turn data from an external API into structured, connected
industrial data that can be used for analysis and applications.

## High-level flow

```mermaid
flowchart LR
    API[Ice Cream Factory API]
    HE[Hosted extractor jobs]
    RAW[CDF Raw: asset rows]
    META[Time-series metadata]
    ASSET[Asset hierarchy transformation]
    LINK[Contextualization transformation]
    FUNC[Datapoint extractor function]
    DP[Time-series datapoints]
    WF[Workflow orchestration]
    OEE[OEE calculation function]
    OUTPUT[OEE time series]

    API --> HE
    HE --> RAW
    HE --> META
    RAW --> ASSET
    ASSET --> LINK
    META --> LINK
    API --> FUNC
    LINK --> FUNC
    FUNC --> DP
    WF -. runs in order .-> ASSET
    WF -. runs in order .-> LINK
    WF -. runs in order .-> FUNC
    DP --> OEE
    LINK --> OEE
    OEE --> OUTPUT
```

The workflow coordinates the two transformations and datapoint extractor.
Hosted extractor jobs and the OEE function use their own schedules.

## Repository layout

| Path | Contents |
|---|---|
| `ice-cream-dataops/modules/bootcamp/ice_cream_api/` | Ice Cream API ingestion resources, transformations, function, and workflow. |
| `ice-cream-dataops/modules/bootcamp/use_cases/oee/` | OEE function, schedule, data-modeling space, and permissions. |
| `ice-cream-dataops/config.test.yaml` | Test environment configuration. |
| `ice-cream-dataops/config.prod.yaml` | Production environment configuration. |
| `cdf.toml` | Cognite Toolkit project defaults. |
| `.github/workflows/deploy.yaml` | Automated Toolkit build and deployment workflow. |
| [`PROJECT_GUIDE.md`](PROJECT_GUIDE.md) | Detailed introduction to the project, CDF concepts, pipeline steps, and onboarding walkthrough. |

## Deployment overview

This repository uses Cognite Toolkit to build and deploy CDF resources. Before
deploying, configure the required CDF project, environment variables, and
credentials for the target environment. Then authenticate with a suitably
permissioned client and run:

```bash
cdf build --env=test
cdf deploy --env=test
```

Use `--env=prod` only when production configuration and authorization are in
place. The GitHub Actions workflow can also deploy on changes to the project
configuration on `main`, or be manually dispatched with an environment
selection.

Never put credentials or secret values in source files or documentation.

## Learn more

For a beginner-friendly explanation of CDF, project use cases, terminology
(including data models, data sets, Raw, extraction pipelines, hosted
extractors, transformations, functions, and workflows), and the detailed
pipeline walkthrough, see [`PROJECT_GUIDE.md`](PROJECT_GUIDE.md).
