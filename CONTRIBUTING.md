# Contributing to Agent Pigeon

**English** · [简体中文](CONTRIBUTING.zh-CN.md)

Agent Pigeon connects existing agent chats on one Windows PC. Contributions that improve delivery, make conversation history easier to inspect, or add support for another client are welcome.

Start with the [README](README.md), [environment guide](docs/environment.md), and [development guide](docs/development.md). The last two guides are in Chinese.

## What to share

When reporting an issue, include the client versions, clear reproduction steps, the expected behavior, and what you actually observed. For messaging issues, also note the delivery mode you requested and the receipt states seen on both ends.

Keep real conversation logs, credentials, private documents, screenshots, and machine-specific paths out of public reports and commits. Keep test and experiment code, fixtures, and output local. Use synthetic data for local fixtures.

## Making a change

- **Client support.** Keep core rules in pure Python and client-specific formats in adapters. For each new client, document which capabilities you verified and what remains untested.
- **Dependencies.** Declare changes in [`pyproject.toml`](pyproject.toml). Review the generated lockfile diff, keep the Conda packages on conda-forge, and leave the developer's environment untouched unless they request a change.
- **Stored data.** When changing a format owned by Agent Pigeon, document its version, migration, backup, and rollback steps. Preserve original records and user decisions throughout the migration.
- **Packaging.** Track new runtime modules and assets in Git. Update the package data in `pyproject.toml` and the source distribution in [`MANIFEST.in`](MANIFEST.in) as needed. Check that a clean checkout works without ignored files.
- **Third-party code.** Check the license before reuse. Credit design references separately from copied or adapted code.

## Checking your work

Run the [static checks and build commands](README.md#documentation-and-development) in the locked environment. Use `--no-isolation` for the build. Add a local test for a behavior that must hold or a failure the change should handle. Maintainers run the full test suite locally.

For messaging changes, distinguish the steps you observed. A `queued` receipt confirms acceptance. Check the receiving chat for delivery and use the original request ID to verify reply retrieval. A successful exit code, a field in an API response, help text, or an agent's own report alone cannot establish the whole round trip.

## Opening a pull request

Summarize the behavior change and why it matters. Include the checks you ran, the evidence you collected, and what remains unverified. If the change affects stored data or installed clients, explain how to roll it back safely.
