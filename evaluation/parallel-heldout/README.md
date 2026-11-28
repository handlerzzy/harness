# Supplemental parallel-investigation experiment

This separately frozen follow-up addresses review feedback that the initial call-chain tasks do not contain independent investigations. Each of these five small held-out repositories has two defective functions in different modules that can be investigated independently; the common wrapper consumes both. The tasks remain small synthetic examples, not evidence about arbitrary real repositories.

The same fixed source version, model alias, image, policy, limits and conservative CNY pricing as the initial experiment apply. The `freeze.json` fixes the task versions and order before any of these tasks are sent to the model. One representative (`order`) is repeated in both arms; the remaining tasks run once per arm. Both arms have the same full task input and total budget, differing only in the collaboration switch. Results are kept separate from the earlier frozen task set.

Acceptance is the same host-controlled, exact Python AST and complete file-set comparison. It is safe from changes to repository tests but can reject correct, equivalent code. Preserve original acceptance results and separately inspect all failures for possible false rejection. Live traces stay in `.scratch/agent-engineering-upgrade/evaluation-runs/` and may contain model-generated text.

Before any supplemental attempt, both arms' identical goals were amended to ask the model to delegate the independent investigations when delegation tools are available, and to investigate directly otherwise. This tests whether the enabled path is actually exercised; the only configuration change between arms remains the switch. The initial frozen set is unaffected.
