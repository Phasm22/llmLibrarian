#!/usr/bin/env python3
"""Pack the Claude Desktop extension (.mcpb) from this checkout's tracked files.

    python scripts/pack_mcpb.py [output.mcpb]

Default output: llmlibrarian-<version>.mcpb in the repo root. A .mcpb is a zip
with manifest.json at the top. The file list is the wheel's `only-include` list
in pyproject.toml, so the extension ships what an installed package would.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXTRA = ("manifest.json", "pyproject.toml", "uv.lock", "README.md")
FIXED_TIME = (2020, 1, 1, 0, 0, 0)  # same input, same bytes


def bundle_files(root: Path = ROOT) -> list[str]:
    # Python 3.10 has no tomllib, and this one list is flat.
    text = (root / "pyproject.toml").read_text(encoding="utf-8")
    block = text.split("only-include = [", 1)[1].split("]", 1)[0]
    listed = [name for name in re.findall(r'"([^"]+)"', block) if name != "src"]
    tracked = subprocess.run(
        ["git", "-C", str(root), "ls-files", "src"], check=True, capture_output=True, text=True
    ).stdout.splitlines()
    return sorted({*EXTRA, *listed, *tracked})


def pack(output: Path, root: Path = ROOT) -> int:
    files = bundle_files(root)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name in files:
            path = root / name
            info = zipfile.ZipInfo(name, FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o755 if path.stat().st_mode & 0o100 else 0o644) << 16
            bundle.writestr(info, path.read_bytes())
    return len(files)


if __name__ == "__main__":
    version = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))["version"]
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / f"llmlibrarian-{version}.mcpb"
    count = pack(target)
    print(f"{target}: {count} files")
