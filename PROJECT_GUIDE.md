# Ice Cream DataOps on Cognite Data Fusion

This guide explains the project for readers who are new to Cognite Data Fusion
(CDF). It describes the use cases and the components configured in this
repository, then introduces the CDF terms used by those components.

> **Scope note:** This guide is based on the configuration and code in this
> repository. It explains what the project is designed to deploy; it does not
> claim that every resource is currently deployed or that every scheduled job
> has run successfully in a CDF project.

## 1. The project in a minute

This repository is a Cognite Toolkit project for a bootcamp. It contains two
industrial-data examples:

1. **Ice Cream Factory API:** collect factory asset structure, time-series
   metadata, and time-series datapoints; organize and connect the data in CDF.
2. **OEE (Overall Equipment Effectiveness):** use factory production and status
   time series to calculate equipment-level performance indicators and write
   the results back to CDF.

The practical problem is that operational data starts in an external API in
source-specific formats. In CDF, that data needs to be ingested, given a
consistent structure, connected to the equipment it describes, and processed
so it can be used by applications and analysis.

## 2. CDF without the jargon

Think of CDF as a cloud workspace for industrial data:

- **A source system** (here, the Ice Cream Factory API) produces data.
- **Ingestion** brings the data into CDF.
- **Raw storage** can preserve source-shaped records.
- **Transformations and functions** clean, connect, or calculate data.
- **Assets, time series, and data models** give the data useful context.
- **Workflows** coordinate steps that must happen in order.
- **Data sets and access groups** help organize and govern the resources.

CDF is not just a database. This project uses its data storage, industrial
data-modeling, extraction, transformation, function, workflow, and access
control services.

## 3. Use cases in this repository

### 3.1 Bring factory data into CDF

The Ice Cream Factory API exposes sites, assets, time-series definitions, and
datapoints. The project configures hosted extractor jobs to collect asset and
time-series metadata. It also has a Python function that requests datapoints
from the API and writes them to CDF.

Once ingested, transformations create an asset hierarchy and associate time
series with assets. This makes it possible to find the signals belonging to a
site or piece of equipment instead of treating every signal as an unrelated
identifier.

### 3.2 Calculate OEE indicators

The OEE function reads the latest source time-series data for each site,
aggregates it at one-minute intervals, and calculates:

- **Off-spec count:** total count minus good count.
- **Quality:** good count divided by total count.
- **Performance:** count rate divided by a 20-units-per-minute reference rate
  (`60 / 3` in the function).
- **Availability:** running status divided by planned status.
- **OEE:** quality multiplied by performance multiplied by availability.

The function writes the calculated indicators as time-series datapoints in an
OEE space. It creates missing output time-series nodes when CDF reports that
they do not yet exist.

These are the formulas implemented in the repository. Their business meaning
and assumptions should be confirmed with the data owner before using them for
operational decisions.

## 4. Architecture and data flow

```mermaid
flowchart LR
    API[Ice Cream Factory API]
    HE[Hosted extractor jobs]
    RAW[Raw table: assets]
    META[Time-series nodes]
    SQL1[Transformation: create asset hierarchy]
    ASSET[Asset instances]
    SQL2[Transformation: contextualize time series]
    LINK[Time series linked to assets]
    FUNC[Datapoint extractor function]
    DP[Time-series datapoints]
    WF[Workflow: hierarchy, contextualization, extractor]
    OEE[OEE function]
    OEEOUT[OEE time series and datapoints]

    API --> HE
    HE --> RAW
    HE --> META
    RAW --> SQL1
    SQL1 --> ASSET
    ASSET --> SQL2
    META --> SQL2
    SQL2 --> LINK
    API --> FUNC
    LINK --> FUNC
    FUNC --> DP
    WF -. orders tasks .-> SQL1
    WF -. orders tasks .-> SQL2
    WF -. orders tasks .-> FUNC
    LINK --> OEE
    DP --> OEE
    OEE --> OEEOUT
```

The dashed workflow connections indicate orchestration, not data movement: the
workflow runs the configured tasks in order. The hosted extractor schedules
are configured separately from this workflow.

### 4.1 Ice Cream API pipeline, step by step

1. **Hosted extractor source:** defines the API host.
2. **Hosted extractor jobs:** request asset CSV data daily and time-series
   metadata hourly.
3. **Mappings and destinations:** map asset rows into the `assets` table in
   the `ice-cream-factory-db` Raw database, and map time-series metadata to
   `CogniteTimeSeries` nodes in `icapi_dm_space`.
4. **Create asset hierarchy transformation:** reads Raw asset rows and writes
   `CogniteAsset` instances into `icapi_dm_space`.
5. **Contextualize transformation:** matches time-series and asset identifiers
   and writes the relationship into the `assets` property on each time series.
6. **Datapoint extractor function:** finds the time series associated with
   sites, calls the API datapoint endpoint, converts timestamps to
   milliseconds, and inserts datapoints into CDF.
7. **Workflow:** runs the asset hierarchy transformation, then the
   contextualization transformation, then the datapoint function. Each task
   is configured with retries and aborts the workflow if it fails.

The workflow definition does **not** list the hosted extractor jobs as tasks.
Those jobs have their own intervals in their job configurations.

The datapoint function has two schedules: one intended to fetch a recent hour
every ten minutes, and another intended to backfill five days daily. The
workflow trigger is configured to start the workflow every fifteen minutes.
Check the `backfill` behavior in the function before relying on incremental
ingestion: the current expression `backfill = backfill or True` makes the value
true even when the schedule passes false, so the incremental path may not run
as intended.

### 4.2 OEE example, step by step

1. The OEE function locates assets and associated time series in the source
   space.
2. It retrieves recent datapoints for `count`, `good`, `status`, and
   `planned_status`.
3. It aggregates values at one-minute granularity and fills status values
   between changes.
4. It derives `off_spec`, `quality`, `performance`, `availability`, and `oee`.
5. It writes the resulting datapoints to `oee_ts_space`, creating the
   corresponding time-series nodes if necessary.

The OEE function has a separate schedule that runs every five minutes. It is
not a task in the Ice Cream API workflow.

## 5. CDF terms used in this project

| Term | Beginner-friendly definition | How it appears here |
|---|---|---|
| **CDF (Cognite Data Fusion)** | Cognite's cloud platform for managing and using industrial data. | The target platform for the resources declared in this repository. |
| **Cognite Toolkit** | A command-line tool that builds and deploys CDF resources from configuration files. | Builds the modules and deploys them to the selected environment. |
| **Module** | A deployable grouping of related CDF resources. | The bootcamp module contains the Ice Cream API and OEE examples. |
| **Data model** | A blueprint describing the structure and relationships of data, such as which properties a time series or asset has. | Uses the Cognite Core model (`CogniteAsset`, `CogniteTimeSeries`) and project-specific spaces for instances. |
| **Space** | A namespace that keeps data-modeling instances organized and separates different data domains. | `icapi_dm_space` holds factory-related instances; `oee_ts_space` is configured for OEE outputs. |
| **Node / instance** | A record that conforms to a data-model view, identified by a space and external ID. | Factory assets and time-series metadata are represented as instances. |
| **View** | A defined set of properties for a kind of instance in a data model. | The transformations and functions use Cognite Core views for assets and time series. |
| **Data set** | A CDF grouping used to organize data resources and apply ownership or access policies. It is metadata about resource organization, not a physical storage location. | The Ice Cream Factory source data set is referenced by the extraction pipeline and associated configurations. |
| **Asset** | A piece of equipment, location, or other item in an industrial hierarchy. | The API's asset rows become `CogniteAsset` instances with parent relationships. |
| **Time series** | A named sequence of values recorded over time, such as machine status or production count. | Signals include `count`, `good`, `status`, and `planned_status`; OEE outputs are time series too. |
| **Datapoint** | One timestamp and value in a time series. | The datapoint function downloads these from the API and inserts them into CDF. |
| **Raw** | CDF's storage for source-shaped records, often before they are modeled or contextualized. | The `assets` table temporarily stores rows from the API's asset CSV. |
| **Extraction pipeline** | A CDF resource used to describe and monitor an extraction process, including its source and related Raw tables. | `ep_icapi_datapoints` records information about the datapoint extraction; the function reports run status to it. |
| **Hosted extractor** | A managed CDF service that connects to an external source, runs configured jobs, applies mappings, and sends records to a destination. | Jobs retrieve asset CSV and time-series metadata from the Ice Cream Factory API. |
| **Source / job / mapping / destination** | The source describes the connection; a job describes what and when to request; a mapping reshapes the response; a destination says where the mapped data goes. | Each hosted extractor pipeline has these YAML configurations. |
| **Transformation** | A repeatable CDF data-processing task, often SQL, that reads from one CDF resource and writes to another. | SQL turns asset rows into a hierarchy and connects time series to assets. |
| **Function** | A piece of code run by CDF to perform custom logic, usually in response to a schedule or orchestration task. | Python functions retrieve datapoints and calculate OEE. |
| **Workflow** | An ordered, dependency-aware set of tasks that CDF can run as one process. | `wf_icapi_data_pipeline` orders two transformations before the datapoint function. |
| **Schedule / trigger** | A time-based or event-based instruction to start a function or workflow. | Function schedules invoke the datapoint extractor and OEE function; a separate workflow trigger starts the pipeline workflow. |
| **External ID** | A stable, human-chosen identifier for a CDF resource or instance. | IDs such as `icapi_datapoints_extractor` let configurations and code refer to resources. |
| **Contextualization** | Connecting data that refers to the same real-world item, even if it came from different source records. | The SQL transformation links each time series to its equipment asset. |
| **Access group / ACL** | A permission group and its access-control rules, defining what a client or user can do. | YAML groups grant the rights needed by developers and extractor/OEE service clients. |
| **Environment** | A target deployment configuration, commonly used to separate testing from production. | `test` and `prod` configurations are selected through the Toolkit and CI workflow. |

### A useful distinction: data model vs. data set

These terms sound similar, but solve different problems:

- A **data model** describes the shape and relationships of data: what an
  asset/time-series instance looks like, and how the two can connect.
- A **data set** groups resources for organization and governance: who owns or
  can work with a collection of data.

Similarly, **Raw** is a place to keep source-shaped rows, while a **data
model** is a structure for representing meaningful entities and relationships.

## 6. What the repository configures

| Area | Purpose | Important project resources |
|---|---|---|
| Ice Cream API metadata ingestion | Pull asset and time-series metadata from the API. | Hosted extractor source, asset and time-series jobs, mappings, destinations. |
| Raw landing area | Store asset CSV rows before modeling. | `ice-cream-factory-db.assets`. |
| Industrial data model | Organize factory data as CDF instances. | `icapi_dm_space`, Cognite Core asset and time-series views. |
| Data governance | Group data and give service clients required access. | Ice Cream data set and auth groups for developers, extractors, and OEE. |
| Asset hierarchy and links | Convert raw assets into CDF assets and connect signals to assets. | `create_asset_hierarchy` and `contextualize_ts_assets` transformations. |
| Datapoint ingestion | Retrieve time-series values from the API and write to CDF. | `icapi_datapoints_extractor` function, extraction pipeline, and schedules. |
| Pipeline orchestration | Run dependent ingestion tasks in sequence. | `wf_icapi_data_pipeline`, its version, and trigger. |
| OEE calculations | Derive performance metrics from source time series. | `oee_timeseries` function, output space, and schedule. |
| Deployment automation | Build and deploy configurations to CDF environments. | GitHub Actions workflow and Cognite Toolkit configuration. |

## 7. Deployment and environments

The root `cdf.toml` points Toolkit at the `ice-cream-dataops` configuration
directory and selects `test` by default. Environment-specific YAML files
provide deployment values. The GitHub Actions workflow builds and deploys
Toolkit resources when relevant project files change on `main`, or when
manually dispatched with an environment selection.

Credentials and project-specific values are supplied through environment
variables and GitHub environment secrets/variables. Do not copy secret values
into documentation or commit them to the repository.

At a high level, deployment follows this sequence:

1. Select the intended environment and configure its required variables and
   credentials.
2. Authenticate with the CDF project using an appropriately permissioned
   client.
3. Build the Toolkit modules for that environment.
4. Review the build output, then deploy the resources.
5. Verify the resources, schedules, workflow runs, and function logs in CDF.

Deployment access should follow the project's least-privilege requirements.

## 8. Suggested onboarding walkthrough

For someone learning CDF, follow the data rather than reading every YAML file
at once:

1. Start with this overview and the two use cases.
2. Inspect the hosted extractor source, jobs, mappings, and destinations to
   see how external data enters CDF.
3. Look at the Raw table definition and one mapped asset row.
4. Read `create_asset_hierarchy` to understand how raw rows become modeled
   asset instances.
5. Read `contextualize_ts_assets` to see how time-series nodes are linked to
   assets.
6. Read the workflow version to understand task order and dependencies.
7. Follow `icapi_datapoints_extractor` from its API request through to the
   CDF datapoint insert.
8. Finally, read `oee_timeseries` and trace its input series, calculation, and
   output series.

When troubleshooting, check the relevant layer in order: source/API response,
extractor job and mapping, Raw or instance destination, transformation run,
workflow/function run, then the resulting CDF data.

## 9. Where to look in the repository

- `cdf.toml` — Toolkit project defaults.
- `ice-cream-dataops/config.test.yaml` and `config.prod.yaml` — environment
  configuration.
- `ice-cream-dataops/modules/bootcamp/ice_cream_api/` — Ice Cream API
  resources.
- `ice-cream-dataops/modules/bootcamp/ice_cream_api/hosted_extractors/` —
  hosted extractor source, jobs, mappings, and destinations.
- `ice-cream-dataops/modules/bootcamp/ice_cream_api/transformations/` — SQL
  and configuration for asset hierarchy and contextualization.
- `ice-cream-dataops/modules/bootcamp/ice_cream_api/functions/` — datapoint
  extractor function and schedules.
- `ice-cream-dataops/modules/bootcamp/ice_cream_api/workflows/` — workflow,
  version, and trigger.
- `ice-cream-dataops/modules/bootcamp/use_cases/oee/` — OEE space, function,
  schedule, and permissions.
- `.github/workflows/deploy.yaml` — automated Toolkit build and deployment.

## 10. Notes for maintainers

- The hosted extractor metadata jobs and the Python datapoint extractor are
  separate ingestion mechanisms; do not assume one replaces the other.
- The workflow task list does not include hosted extractor jobs or the OEE
  function.
- Confirm function scheduling, data freshness, and the `backfill` default
  before depending on incremental datapoint ingestion.
- Confirm the OEE formula assumptions, missing-data behavior, and division by
  zero handling with the business/data owner.
- Keep credentials in the configured secret store, and review access groups
  whenever adding a new function or CDF resource.
