# Development tasks

These five tasks are development inputs, not held-out evaluation. Their
baselines and host-side rules are separate; the rules inspect Python syntax
without importing or executing repository code. They intentionally check a
specific solution structure and therefore reject some equivalent solutions.
Do not treat their results as a general measure of model quality.

Each `task.json` names the goal, fixed image ID and rule. The source baseline
is the corresponding `baseline` directory and `rule.json` is host-controlled.
Use a fresh task output directory for every attempt and retain failures as
well as successes. If a held-out task informs changes to prompts or policy,
move that task into development and create a new held-out task.

Run one reproducible scripted attempt using the same task interface and HTTP
transport as a normal run:

```sh
aster-evaluate --task evaluation/development/addition --output /tmp/aster-evaluation \
  --script evaluation/development/addition/script.json
```

The recorded image ID must exist locally. To opt into a real provider, set
`ASTER_API_KEY` and replace `--script ...` with `--live --base-url URL --model
MODEL`. Set `--max-model-attempts` and `--token-budget` for each live trial;
normal test runs never enable live mode. Optional `--input-price-per-million`,
`--output-price-per-million`, and `--currency` estimate only usage reported by
the provider; missing usage is never presented as free. Check the provider's
actual invoice and reserve budget for failed attempts. Reports are stored for
each started task under its task ID and distinguish execution, ordinary
verification, independent acceptance, patch availability, replay and budget.

The first live development trials are for cost calibration. Decide the number
of follow-up tasks and repetitions only after observing their real consumption;
there is no measured price or representative success rate in this fixture set.
Keep a record of every trial, including failures. The overall experiment's
200 CNY target is a spending goal, not a billing limit imposed by this runner.

The independent acceptance adapter accepts declarative source AST comparisons
only, and requires the complete file set to match the rule. Arbitrary executable
validation rules are rejected; broader behavioral rules need a separate
isolation design. This deliberately narrow contract can reject valid changes
that introduce files or use a different implementation.
