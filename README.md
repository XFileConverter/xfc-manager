# xfc-manager

Module manager and updater: registry client, installs, staged updates, rollback, uv environments

| | |
|---|---|
| Module id | `xfc.manager` |
| Kind | manager |
| Manifest | [`pyproject.toml`](pyproject.toml) → `[tool.xfc]` |

Part of [XFileConverter](https://github.com/XFileConverter). See
[xfc-docs](https://github.com/XFileConverter/xfc-docs) for the architecture and conventions.

## Development

```sh
uv sync          # creates .venv with the dev dependencies
uv run pytest    # tests
uvx ruff check . && uvx ruff format .
```

## Releasing

Set `project.version` in `pyproject.toml`, commit, then push a matching tag `vX.Y.Z`.
CI builds and publishes the release (`xfcdev.py release xfc-manager X.Y.Z` does all of it).
Pre-releases (`X.Y.Zrc1`, `a1`, `b1`) are published on the beta channel.
