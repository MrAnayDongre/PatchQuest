# Why did this run fail?

`patchquest why RUN` finds the step where a failed run was lost. It does not read the log and guess. It reruns the run from the
checkpoint before each step where the model answered, several times, and compares how often it now succeeds.

```
$ patchquest why --demo          # a made-up failure with a simulated model; needs no key and no GPU

step          redo it  keep it
planning          7/8      0/8  <- lost here
patching          0/8      0/8
testing           0/8      0/8

Lost at planning: redone from there the run succeeds 7 of 8 times, with that step kept 0 of 8.
```

**Redo it**: rerun this step and everything after it. **Keep it**: leave this step as it was and rerun only what follows. If redoing a
step rescues the run and keeping it does not, that step lost the run. Here the plan sent the coder to the wrong file, and no amount of
retrying the patch could recover from that.

## Using it

```bash
patchquest why RUN                                   # judged by the run's own tests
```

Reruns have to start from the files the run started from; `why` refuses if they differ.

Cost is `--runs` (default 8) reruns for each of up to three steps: planning, patching and repair. Each rerun only repeats what comes
after its checkpoint. Reruns are ordinary forks, so `patchquest lineage RUN` lists them and each can be inspected. They work in shadow
copies and never write the repository.

## When it says it does not know

A model is random, so one rerun that works proves little. A step is named only when the gap between *redo* and *keep* passes Fisher's
exact test at 0.05, corrected for the number of steps.
Otherwise the answer is one of:

- **It could be chance.** Use more `--runs`.
- **No rerun succeeded from any step.** The model does not solve this task as set up; retrying will not help.

Reruns that never reached the model (timeouts, rate limits) are left out of the counts.

## Limits

- The step is a phase, not a token. If repair took three rounds, `why` says "repair", not which round.
- Two mistakes that must both be fixed show up as the earlier one.
- A model at temperature 0 repeats itself, so every rerun fails the same way.
- Nobody is asked anything during reruns, so a command you approved by hand in the original run is denied in them.
- It works on PatchQuest runs. A log from another agent has no checkpoints to rerun from.
