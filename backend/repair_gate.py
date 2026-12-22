"""Compare two disposable arithmetic smoke-test snapshots on SonarCloud."""
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.config import Settings
from backend.services.sonar import SonarConfig, SonarService


def compare(original, repaired, service):
    if not all(isinstance(src, str) and 0 < len(src) <= 16000 for src in (original, repaired)):
        raise ValueError("Expected two bounded Python modules")
    if original == repaired:
        raise ValueError("Unchanged repair")
    with TemporaryDirectory(prefix="proofshift-compare-") as tmp:
        root = Path(tmp)
        for name, source in (("base", original), ("candidate", repaired)):
            src = root / name / "src"
            src.mkdir(parents=True)
            (src / "arithmetic.py").write_text(source, encoding="utf-8")
        base = service.scan_and_compare(run_id="arithmetic", candidate_id=None, source_dir=root / "base")
        if not base.scan_id or not base.analysis_id or base.quality_gate_status == "UNVERIFIED":
            return {"verified": False, "baseline": base.to_contract_evidence()}
        candidate = service.scan_and_compare(
            run_id="arithmetic", candidate_id="A", source_dir=root / "candidate",
            baseline_project_key=base.project_key, baseline_scan_id=base.scan_id)
        verified = bool(candidate.analysis_id and candidate.quality_gate_status == "OK"
                        and candidate.new_high_severity_issues == 0)
        return {"verified": verified, "baseline": base.to_contract_evidence(),
                "candidate": candidate.to_contract_evidence()}


def main():
    settings = Settings()
    config = SonarConfig(enabled=True, base_url="https://sonarcloud.io",
                         token=settings.sonar_token, organization=settings.sonar_organization,
                         base_key=settings.sonar_base_key, candidate_key=settings.sonar_candidate_key, timeout_seconds=600.0)
    if "Arjunbn06_ProofShift" in (config.base_key, config.candidate_key):
        raise ValueError("Use dedicated comparison projects, never the main project")
    request = json.load(sys.stdin)
    evidence = compare(request["original"], request["repaired"], SonarService(config))
    print(json.dumps(evidence))


if __name__ == "__main__":
    main()
