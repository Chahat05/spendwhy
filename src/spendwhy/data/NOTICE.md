# Bundled sample data

`focus_sample_10000.csv.gz` is `FOCUS-1.0/focus_sample_10000.csv` from the FinOps Foundation's
FOCUS Sample Data repository (https://github.com/FinOps-Open-Cost-and-Usage-Spec/FOCUS-Sample-Data),
gzip-compressed, otherwise unchanged. It is anonymized real billing data from AWS, Microsoft Azure,
Google Cloud and Oracle Cloud, licensed CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/).

The 100k-row sample used in the README is not bundled; `spendwhy load --sample 100k` downloads it from
the same repository and checks its sha256.
