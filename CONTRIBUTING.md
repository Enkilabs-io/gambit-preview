# Contributing

Thanks for helping.

- Open an issue before a large change so we can agree on the shape first.
- Keep the scope tight: the scanner, the weekly diff, and the digest. Hosted or multi-user features are out of scope for this repository.
- Add or update a test in `tests/` for every behavior change. `make test` must pass with no network access.
- No new runtime dependency without a reason in the pull request.
- Keep the scanner polite: an honest user agent, no browser spoofing, low concurrency, a per-host delay, and no working around rate limits or blocks. See "Being a good citizen" in the README for what Gambit does and does not do with robots.txt.

By contributing you agree that your contribution is licensed under the MIT License in `LICENSE`.
