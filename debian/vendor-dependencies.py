#!/usr/bin/env python3
"""Merge per-architecture vendor selections, retaining required crate sources."""

import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--target-features", action="append", required=True)
    args, filters = parser.parse_known_args()

    # vendor-filterer 0.5.18 applies dependency-kind filtering to its accumulated
    # platform set, discarding earlier targets' dependencies. Filter separately
    # and merge the real crate payloads in preference to resolution stubs.
    with tempfile.TemporaryDirectory(prefix="cloud-hypervisor-vendor-") as temporary:
        selections = []
        for selection in args.target_features:
            target, features = selection.split("=", 1)
            output = Path(temporary) / target
            subprocess.run(
                [
                    "cargo", "vendor-filterer",
                    "--manifest-path", "cloud-hypervisor/Cargo.toml",
                    "--no-default-features", "--features", features,
                    "--keep-dep-kinds", "no-dev", "--platform", target,
                    *filters, str(output),
                ],
                check=True,
            )
            selections.append(output)

        args.output.mkdir(parents=True, exist_ok=True)
        for name in sorted({p.name for output in selections for p in output.iterdir()}):
            candidates = [output / name for output in selections if (output / name).is_dir()]
            # Stubs contain only Cargo.toml and optionally empty target files;
            # the checksum manifests identify the retained upstream payload.
            def payload(crate):
                return json.loads((crate / ".cargo-checksum.json").read_text())["files"]

            source = max(candidates, key=lambda crate: len(payload(crate)))
            retained = payload(source)
            for candidate in candidates:
                if len(payload(candidate)) < len(retained):
                    continue
                for path, checksum in payload(candidate).items():
                    if path in retained and retained[path] != checksum:
                        raise ValueError(f"Conflicting vendor contents: {name}/{path}")
            shutil.copytree(source, args.output / name)


if __name__ == "__main__":
    main()
