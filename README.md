# Repo2skills

Repo2skills extracts reusable practices from the review and revision history of merged GitHub pull requests. It aligns reviewer feedback and author responses with commits and code changes, then uses a language model to produce standalone skills with separate evidence records. Select a repository with `--repo OWNER/REPO`. Setup and commands are documented in the [usage guide](docs/usage.md).

For [Terminal-Bench Science (TB-Science)](https://github.com/harbor-framework/terminal-bench-science), Repo2skills groups merged pull requests by task and orders each task's revisions by merge time. It uses comparable rollout results to identify revision windows and produces one general task-design summary per merged pull request. The statistical collection also covers task designs and revisions across disciplines, including designs documented in a single version without rollout comparisons.

[Statistical and machine learning skills](outputs/statistical-inference/README.md) · [Browse the TB-Science skills and evidence](outputs/README.md) · [Extraction pipeline](docs/architecture.md)
