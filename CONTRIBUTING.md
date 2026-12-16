# Contributing to Agent Workshop

Start with a small reproducible problem or a clear example of a missing workflow. Use [private reporting](SECURITY.md#report-a-concern) for security concerns. Keep real project data, local client profiles, generated launchers and model logs out of issues and patches.

## Set up a checkout

Use Python 3.12 and Git for local development. Node.js is needed for Studio interaction tests and rebuilding its embedded assets. Run these commands in a fresh checkout.

```sh
uv venv --managed-python --python 3.12
uv pip install -e ".[dev]" pip setuptools wheel
```

Activate the environment as described in [Quick start](docs/getting-started/README.md#install-the-cli). Keep local experiments outside the repository. Run the checks with bytecode and pytest cache writes disabled.

```sh
python -B -m pytest -p no:cacheprovider -q
python -I -B examples/try_workshop.py
python -B scripts/pre_commit_guard.py
python -B scripts/release_audit.py --json
```

Tests use disposable files, Git repositories and simulated workers. No provider key is required. Some symlink tests require operating system privileges. Report any skips with the operating system and Python version. The test matrix includes Python 3.10 through 3.13 on Windows, Linux and macOS. Only claim platforms you actually verified.

The release audit checks all reachable commits locally. Its default email policy accepts GitHub private commit addresses and the existing local test domain. Use a GitHub no-reply address for contributions. Do not rewrite other people's history to resolve an audit result. A checkout with IDE caches or generated files may need a fresh copy for the release audit.

This project distributes source. The `Private :: Do Not Upload` [PyPI classifier](https://pypi.org/classifiers/) prevents an accidental index upload under a name used by an unrelated package. The [MIT license](LICENSE) covers the project's code. The [client bundle](docs/guides/client-bundle.md) is machine-specific.

## Work on Studio

Edit `ui/studio/src/` and the shared `assets/brand/mark.svg`. The build generates `src/agent_workshop/mcp_server/ui/studio.html`. Keep the source and generated file in the same change. From the repository root run the following commands.

```sh
npm --prefix ui/studio ci --ignore-scripts
npm --prefix ui/studio run build
```

Use the lockfile without upgrading unrelated packages. Keep the HTML self-contained and below 1 MiB. If you change dependencies, check what the build embeds and update [the notices](src/agent_workshop/mcp_server/THIRD_PARTY_NOTICES.txt). Verify the narrow and wide layouts with synthetic data. Never use a screenshot of a real user's workspace or inbox.

## Send a focused change

- Describe the user-visible behavior before and after the change.
- Add a minimal regression case. For routing, include a nearby request that must stay quiet. Keep prompts and project names fictional.
- If a command, tool or setting changes, update its reference, client guidance, examples and tests. Keep both readmes aligned.
- State what you ran, what you skipped and any remaining uncertainty. Review the final diff and remove incidental artifacts before requesting review.
