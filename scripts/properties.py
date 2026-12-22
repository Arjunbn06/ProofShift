"""Run a replayable batch of positive and negative ProofShift contract checks."""
import json
import random
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.atomic import contained
from backend.services.patch import PatchValidationError, parse_and_validate_diff
from backend.services.sandbox import SandboxSecurityError, validate_safe_relative_path


def check_batch(seed, count):
    rng = random.Random(seed)
    counts = dict(accepted=0, rejected=0, mismatches=0)
    failures = []
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "linked").symlink_to(root.parent)
        for index in range(count):
            parts = ["p" + format(rng.getrandbits(48), "x") for _ in range(rng.randrange(1, 7))]
            name = "/".join(parts) + ".py"
            bad = rng.choice(["../", "/abs/", "p/../../", "C:/", "p\\..\\", "x\x00/"])
            diff_path = rng.choice(["backend_other/", "backend/../", "/backend/", "backend/tests/"])
            for kind, path, valid in [
                ("artifact", name, True), ("artifact", rng.choice(["linked/", "../", "/"]) + name, False),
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
