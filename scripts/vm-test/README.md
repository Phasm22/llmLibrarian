# Clean-install test in a macOS VM

Gatekeeper, launchd and first-run behaviour depend on having no earlier state, so
they can't be tested on a machine that already runs llmLibrarian. This clones a
clean macOS guest with [Tart](https://github.com/openai/tart), installs a committed
state of this checkout by following the README, checks it, and deletes the clone.

```bash
scripts/vm-test/clean-install.sh                # test HEAD
scripts/vm-test/clean-install.sh --ref COMMIT   # test another commit
scripts/vm-test/clean-install.sh --keep         # leave the VM running to look around
VERBOSE=1 scripts/vm-test/clean-install.sh      # also stream command output
```

It prints one PASS or FAIL line per check and exits non-zero if any check fails, a
phase dies early, or the clone could not be deleted.

## Requirements

- Apple silicon Mac, about 60 GB free, 8 GB RAM to spare.
- Tart, unpacked anywhere: on `PATH`, at `~/.local/opt/tart/tart.app`, or `TART=/path/to/tart`.
- The guest image, `ghcr.io/cirruslabs/macos-sequoia-vanilla:latest` (24 GB download,
  once). The script refuses to fetch it unless you pass `--pull-image`. It is a
  third-party image with the published login `admin`/`admin`. Override with `LLMLI_VM_IMAGE`.
- Network: each run downloads uv, Python, the locked packages and the embedding model.

## What goes into the VM

A git bundle of the tested commit, the two scripts here, and synthetic notes written
inside the guest. Never an index, an env file, a token or a personal folder.

## Not covered

- Gatekeeper's dialogs and the "Open Anyway" button (needs clicking); the script checks
  that a quarantined copy is refused, and that one cleared of the flag before its first
  launch opens.
- Installing the `.mcpb` in Claude Desktop (needs a sign-in). It unpacks the bundle and
  starts its server over stdio instead.
- The macOS permission prompt for `~/Documents` (needs clicking). The script records
  "Don't Allow" for it and checks that the index survives. For `~/Desktop` it
  leaves the prompt unanswered and checks that the MCP server still answers.
- The `image` and `ocr` extras, and `pal ask` (needs Ollama and a model).
