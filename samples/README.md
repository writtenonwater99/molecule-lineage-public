# Sample Files

Sample inputs and outputs for the zero-PHI PBM claims benchmark at [moleculelineage.com/audit/](https://moleculelineage.com/audit/). Both files are also served from the site under `/samples/`.

| File | What it is |
| --- | --- |
| [`molecule-sample-pbm-claims-deidentified.csv`](molecule-sample-pbm-claims-deidentified.csv) | A deterministic 30-row de-identified claims extract in a typical PBM layout. Every member, prescriber, and pharmacy field is synthetic (`Sample, Plan Member 01`, `000-00-0001`, `SMPL000001`, ...). |
| [`molecule-sample-pbm-fiduciary-audit.pdf`](molecule-sample-pbm-fiduciary-audit.pdf) | The paginated committee PDF that `/audit/` produces from that CSV (5 pages, run hash `mlin_run_v1:0656e90e1d7c0ea0`, release `20261206-01`). |

## What the sample exercises

Load the CSV on `/audit/` to see each control at work. The 30 raw rows become 27 net claims:

- the `7` identifying columns (`Member_Name`, `DOB`, `SSN`, `Member_ID`, `Rx_Number`, `Prescriber_NPI`, `Pharmacy_NCPDP`) are dropped in browser memory before any benchmark runs;
- `1` reversal pair is netted and `1` rejected claim is excluded;
- `1` high-deductible plan claim carries its deductible amount;
- `2` medical-benefit rows are billed by HCPCS J-code (`J1335`, `J2426`) and benchmarked against CMS Part B payment limits;
- retail, mail, and specialty fills of the same NDC feed the same-NDC Mail/Specialty vs. Retail unit-rate comparison.

The `mlin_run_v1` run hash is computed from the de-identified totals and the release served, never from member fields, so the same file against the same release always reproduces the same hash. A later release produces a different hash.

The report is acquisition-cost and formulation triage grounded in published CMS and FDA files, not a Medi-Span AWP contract guarantee audit. CMS NADAC is a pharmacy acquisition cost survey, as published by CMS.
