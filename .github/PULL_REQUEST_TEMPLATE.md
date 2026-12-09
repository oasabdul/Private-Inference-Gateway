## Summary

<!-- What problem does this change solve, and how? -->

## Related issue

<!-- Link an issue or explain the motivation. -->

## Type of change

- [ ] Bug fix
- [ ] Feature
- [ ] Documentation
- [ ] Test or CI improvement
- [ ] Refactor with no behavior change

## Testing

<!-- Commands run and their results. -->

```text
uv run ruff check .
uv run mypy src
uv run pytest -m "not integration" -q
```

## Checklist

- [ ] The change is focused and described above.
- [ ] Tests cover new behavior or the fixed defect.
- [ ] Documentation and examples are updated where behavior changed.
- [ ] `CHANGELOG.md` has an entry under `Unreleased` for code or test changes.
- [ ] No prompts, API keys, tokens, authorization headers, or other secrets are
      logged, committed, or added as metric labels.
- [ ] Authentication and rate limiting still fail closed on backend outages.
- [ ] Streaming retries still stop once response bytes have been sent.
- [ ] Token usage is read from the upstream, never estimated.
- [ ] Example configurations still validate (if changed).

## Deployment notes

<!-- Configuration migrations, rollout concerns, or "none". -->
