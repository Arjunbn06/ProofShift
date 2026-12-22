"""Run a replayable batch of positive and negative ProofShift contract checks."""
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.atomic import contained
from backend.services.patch import PatchValidationError, parse_and_validate_diff
from backend.services.sandbox import SandboxSecurityError, validate_safe_relative_path


def check_batch(seed, count):
    # Enumerate a balanced, replayable matrix. Seeds label cases, never secrets.
    if type(seed) is not int or not 0 <= seed < 2**48 or count < 0:
        raise ValueError("Invalid seed or count")
    counts = dict(accepted=0, rejected=0, mismatches=0)
    failures = []
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "linked").symlink_to(root.parent)
        for index in range(count):
            case = seed + index
            depth = 1 + (case // 72) % 6
            name = "/".join(f"p{seed:x}_{index:x}_{i}" for i in range(depth)) + ".py"
            bad = ["../", "/abs/", "p/../../", "C:/", "p\\..\\", "x\x00/"][case % 6]
            diff_path = ["backend_other/", "backend/../", "/backend/", "backend/tests/"][(case // 6) % 4]
            escape = ["linked/", "../", "/"][(case // 24) % 3]
            for kind, path, valid in [
                ("artifact", name, True), ("artifact", escape + name, False),
                ("sandbox", name, True), ("sandbox", bad + name, False),
                ("patch", "backend/" + name, True), ("patch", diff_path + name, False)
            ]:
                try:
                    if kind == "artifact":
                        contained(root, path)
                    elif kind == "sandbox":
                        validate_safe_relative_path(path)
                    else:
                        diff = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-x\n+y\n"
                        parse_and_validate_diff(diff, ["backend/"])
                    accepted = True
                except (ValueError, SandboxSecurityError, PatchValidationError):
                    accepted = False
                counts["accepted" if accepted else "rejected"] += 1
                if accepted != valid:
                    counts["mismatches"] += 1
                    if len(failures) < 3:
                        failures.append(dict(index=index, kind=kind, path=path, expected=valid))
    return dict(**counts, failures=failures)


if __name__ == "__main__":
    print(json.dumps(check_batch(int(sys.argv[1]), 10000)))
