# M2a development diagnosis methods v1

The full system alert selects the common cases for diagnosis. Each baseline runs in a subprocess with only the evidence listed below. The evaluator attaches case labels after diagnosis.

| Method | Input and ranking |
| --- | --- |
| Lineage only | Use the fixed stage graph. Rank nearest to the published result first, starting at aggregation. |
| Observed divergence | Map failed runtime checks to their emitting stages. Rank flagged stages in pipeline order. |
| Reference-assisted divergence | Compare the observed source identity and stage fingerprints with the trusted controls. Rank differing stages in pipeline order. If an earlier stage lacks evidence, report ambiguity without choosing a top stage. Compare the diagnostic join before publication suppression. |
| Counterfactual replay | Consider candidates in reference rank, then observed rank, then remaining pipeline order. Try at most one eligible intervention per stage and four total. Record elapsed time, peak working set when available, failures, and residual counts. Stop when every required oracle property has a measured zero residual. |

For development data faults, retain the observed execution and independently trusted original inputs. The replay checks the original execution hashes, worker and pipeline code hashes, Python and engine versions, and platform. It changes one input identified by its differing digest. The same v2 worker reruns the pipeline in a new workspace. The evaluator independently reconciles the trusted reference and compares all four replay output tables by row multiplicity. It also records whether the replacement run would publish and whether its input digests match the trusted inputs.

For aggregation replacement, Polars recomputes the grouped table from the observed diagnostic join. The worker validates the replacement and makes the publication decision in new scratch storage. Replay compares every stage against the independently reconciled control and checks that the replacement did not change the observed upstream rows.

For cleaning replacement, Polars reassesses every row of the unchanged source. The worker requires exactly one assessment per source ordinal and accepts only declared rule identifiers. It uses that assessment to run the original join, aggregation, and publication checks. Replay compares every resulting stage with the trusted control.

For join replacement, Polars rebuilds lookup matches using the observed cleaned rows and the original lookup. The worker verifies the multiset of ordinals, keys, and zone names before rerunning aggregation and publication checks. Replay checks that the cleaned rows remain unchanged and compares the resulting tables with the trusted control.

~~~text
python -m experiments.m2a.compare_development_diagnosis --journal path/to/development.jsonl
python -m experiments.m2a.compare_development_diagnosis --journal path/to/development.jsonl --retained-attempts path/to/attempts --trusted-raw data/raw
~~~

Use `--scratch-dir` to choose an existing directory for temporary replay files. The command releases replay files after each case.

The [development matrix notebook](../experiments/kaggle_upload/kaggle_m2a_development_matrix.ipynb) runs all 36 January 2024 development cases in batches of nine. It saves each batch's compact journal, detection and diagnosis outputs, and checksum manifest. The notebook retains execution files through diagnosis, then releases the batch's scratch storage. Set `batch_offsets` to run a subset of batches.

After downloading all four batches, verify the journals, compared methods, and replay records against the pinned inputs and recorded case evidence. Re-executing a replay requires retained stage files.

~~~text
python -m experiments.m2a.verify_development_matrix --evidence path/to/m2a-development-matrix --commit <source-commit>
~~~

The [four-case Kaggle development pilot](https://www.kaggle.com/code/ananyatiwari0212/dic-m2a-compact-pilot-35a6293) triggered diagnosis in all four cases. Observed and reference-assisted divergence both ranked ingestion for duplicate records, cleaning for the fare threshold, aggregation for sum to mean, and join for the duplicate lookup. The compact journal has fingerprints and reports. Its execution files are unavailable, so the replay arm abstained for those archived cases.

The first [36-case development run](https://www.kaggle.com/code/ananyatiwari0212/dic-m2a-development-matrix-be7340d) exposed an interaction between Parquet serialization and the schema-only baseline. Appending duplicate rows through Polars changed both audited timestamp columns from `TIMESTAMP` to `TIMESTAMP_NS`, causing schema-only alerts in all nine duplicate-ingestion cases. The injector now preserves the audited columns and types, checks the appended rows with Polars, and requires the worker to record a schema match.

The current worker integration supports the four development interventions. A hand-built wrong-key fixture also exercises join replacement and downstream replay. The full matrix needs reviewed definitions, the experimental freeze, and verified results.
