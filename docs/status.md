# Current work

The code includes explicit model defaults, accuracy and card-length rules, stale-memo
re-ask detection, topic-only memo seeds, worker-send requeues, configurable recognition
vocabulary and confirmation-line gating. References are optional through `--context-file`.

## Validation

- Before this update: 219 unit tests passed.
- After this update: 217 unit tests passed. Two tests of an unused mandatory-brief helper were removed with that helper; references remain optional.
- Model accuracy replay, confirmation-threshold calibration and live audio/UI timing
  have not been verified by this update. Do not treat comments as completed validation.

## Remaining work

Run the replay tools against an explicitly selected recording, grade technical accuracy,
and check card lengths. Check the memo's grounding, verify zero missed questions at
the confirmation threshold, and run an audio/UI practice session before claiming
those quality checks passed. `scripts/verify_worker_protocol.py` checks response formats;
it does not establish technical accuracy. `docs/replay-pass-rules.md` defines the sample
card checks and `scripts/replay_cards.py` accepts a recording directory.
