# The duplicate-row experiment

## Recorded result

The supplied Kaggle reports record the January 2024 clean fingerprint (`rows=2870188;logical_hash=26490451740393269596323632`). The injected duplicate lookup row produced 50 extra rows and a $4,134.35 revenue delta across 22 daily-zone groups. The fault run was blocked and the last-known-good publication remained selected. Four clean-control runs cover only three distinct month-periods, so they are regression controls, not a low false-alarm estimate. The M1.1 Kaggle Linux runs measured 3.23 to 3.83 GB peak process working set for clean runs and 2.74 GB for the fault run using `ru_maxrss`; these process high-water measurements do not represent total system or container memory and should not be compared directly with another platform. The evidence package includes both historical contract files, so the verifier can check the reports against the bundled contract. It checks internal consistency and recorded aggregates, but cannot reproduce row-level results without the Parquet files; see [M1 evidence package status](../results/m1/README.md).

## How a run is evaluated

`experiment-m1` runs each pipeline attempt in its own subprocess, executes the clean run, injects one exact lookup-row copy for the selected key, runs the blocked fault case, evaluates it against separate ground truth, and independently reconciles saved Parquet outputs. The detector subprocess has an audit guard that fails if it opens a `ground_truth*` path. For `N_k` cleaned input trips matching the key, expected row inflation is `N_k × 1`. Duplicating the exact row doubles that zone's trip count and revenue; per-zone average fare stays unchanged because numerator and denominator both double.

## CI and full-data validation

Windows and Linux CI run the small fixture suite on Python 3.10 and 3.13. The full-data benchmark runs on Kaggle; archived historical evidence is checked with `python experiments/kaggle_upload/verify_kaggle_results.py <archive-or-folder>` and does not require raw TLC data.

## Run the full-data validation on Kaggle

The local Windows environment may not have enough memory for every multi-million-row run. A CPU-only Kaggle Notebook is suitable for the DuckDB workload; the GPU is not used. Kaggle documents a CPU session with 4 CPU cores and 30 GB of RAM, with sessions up to 12 hours, subject to availability.

1. After committing the tested source on a branch, build the source archive and provenance sidecar with `python experiments/build_source_archive.py --revision HEAD`. Upload both files as a Kaggle Dataset. The sidecar records the source commit, tree, and archive checksum; `SOURCE_REVISION.json` is also embedded in the ZIP.
2. Upload `experiments/kaggle_upload/kaggle_m1_validation.ipynb` as a notebook, record its saved Kaggle version identifier in the notebook cell if the environment does not expose it, and attach the Dataset containing the ZIP and sidecar as input.
3. Enable Internet in notebook settings, select a CPU runtime, and run all cells. The notebook downloads official TLC sources and verifies the expected SHA-256 checksums before processing.
4. Download `dic-m1-validation-results.zip` from the notebook output and inspect the reports and Parquet reconciliation. The export includes the exact contract, report schema, source provenance, and selected Parquet evidence. Package the compact report and manifest evidence with `python experiments/package_m1_evidence.py --source <extracted-results> --source-archive <uploaded-source.zip>`; the package script rejects a report/contract hash mismatch.

The notebook runs the February 2024 and January 2025 clean controls, two January 2024 clean runs for fingerprint repeatability, and the blocked M1 duplicate-key experiment. It exports the January clean run named by reconciliation, its manifest and contract hash, the repeat run, and the fault evidence. It evaluates against private ground truth inside the Kaggle run but keeps that file out of the ordinary result export. This single fault is not a recall or false-alarm benchmark.
