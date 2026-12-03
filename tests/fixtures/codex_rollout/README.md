# Deployment Test paired controls

Run `test_audit_codex_rollout.py::test_paired_controls` on Deployment Test with
the candidate installed, an authenticated Codex CLI, Node, Git Bash, and Python
with the embedding dependencies. Use the repository's bounded Windows runner
and set `ZMEM_TEST_CODEX_ROLLOUT` to a JSON object with the following string
fields. Use absolute paths for `codex`, `node`, `bash`, `model-dir` and
`model-file`. Set `model-sha256` to the pinned MiniLM SHA-256 from the real-model
CI job. The standalone driver accepts the same inputs as arguments along with
`--kit` and `--report`.

The run creates a disposable store for each case. It enables only the reviewed
test hook for the isolated invocation and disables connected apps, plugins,
shell tools, and web search. Use a test account without a user hooks file.

The report keeps the same three frozen controls for MiniLM and lexical modes,
with passive delivery on and off. The original lexical paraphrase remains
scored even if the lexical matcher abstains. The separate overlapping-term
lexical control must verify delivery on and zero delivery off. Both lanes must
preserve task-supplied answers, reject the wrong attribute, and emit zero
context in the off controls.
