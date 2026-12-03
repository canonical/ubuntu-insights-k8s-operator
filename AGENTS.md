# AGENTS.md

Juju charm `ubuntu-insights-server-k8s` for the Ubuntu Insights server. Setup, build and release details live in [CONTRIBUTING.md](CONTRIBUTING.md).

## Commands

Run checks through `tox`: it exports `PYTHONPATH=.:lib:src` that `uv run pytest` lacks, so imports fail without it.

```bash
tox                                # lint -> unit -> static -> coverage-report (what CI runs)
tox -e format                      # ruff format + autofix
tox -e unit -- -k test_open_port   # one test; use -k, since tox always appends tests/unit
```

## Layout

- `lib/charms/` is fetched from Charmhub (`charm-libs` in `charmcraft.yaml`), not written here.
- The workload image is built by `insights_rock/rockcraft.yaml` from the `ubuntu/ubuntu-insights` repo at a pinned tag; the server source is not in this repo.

## Integration tests

Order-dependent and needs built artifacts and a Juju model; run the whole file with the flow in [CONTRIBUTING.md](CONTRIBUTING.md#integration-tests).
