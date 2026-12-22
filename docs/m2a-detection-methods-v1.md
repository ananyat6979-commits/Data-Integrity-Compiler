# M2a development detection methods v1

These four arms implement the detection comparison in protocol v1.2. Review their inputs and checks before the experimental freeze. The development command compares observed runtime evidence and produces decisions for later scoring.

| Arm | Allowed observations |
| --- | --- |
| Row count only | Compare the input count with the pinned source inventory and the diagnostic join count with the contract's expected join count. |
| Schema only | Compare the ordered source columns and physical types with the audited cohort. |
| Contract rule only | Check exact cleaning retention, configured join keys, lookup uniqueness, join cardinality, unmatched keys, and diagnostic join row conservation. |
| Full system | Use the union of the preceding checks, source attestation against the pinned audit, and exact grouped reconciliation of counts, revenue, and average fare. |

Every arm receives its allowed subset of the same observed runtime facts. A failed check produces an alert. An arm passes when all its required checks are available and pass. Otherwise it abstains and reports the missing checks. A report's publication decision is separate from these detector decisions.

Source audit failures now record the expected and observed row counts, the physical schema comparison, and the file content comparison. Older journals that carry only the combined audit failure support a full-system alert, with unavailable individual observations for the row count and schema arms. Runtime failures without applicable observations leave the methods without a decision.

The command reads and validates the journal in the evaluator process. Each detector gets a fresh subprocess in an empty working directory with only its allowlisted boolean observations on standard input. The detector rejects extra fields and aborts on attempts to open a path component starting with `ground_truth`. The evaluator attaches case labels only after the detector returns.

```text
python -m experiments.m2a.compare_development_detectors --journal path/to/development.jsonl
```

The verified four-record [Kaggle storage pilot](https://www.kaggle.com/code/ananyatiwari0212/dic-m2a-compact-pilot-35a6293) exercises these arms with the following outcomes. Its older ingestion failure provides only the combined audit result.

| Development case | Row count | Schema | Contract rules | Full system |
| --- | --- | --- | --- | --- |
| Duplicate ingestion | Abstain | Abstain | Abstain | Alert |
| Cleaning fare threshold | Pass | Pass | Alert | Alert |
| Aggregation sum to mean | Pass | Pass | Pass | Alert |
| Duplicate lookup key | Alert | Pass | Alert | Alert |

Distribution alerts remain disabled under D9. These four engineering cases exercise the entry point. Benchmark recall and diagnosis require the frozen evaluation and verified results.
