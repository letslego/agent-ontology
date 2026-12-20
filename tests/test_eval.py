"""The golden set scores the ontology, and a broken definition lowers the score."""

from pathlib import Path

from agent_ontology import OntologyService, demo_data
from agent_ontology.cli import main
from agent_ontology.evaluate import run_golden
from agent_ontology.loader import validate_ontology

GOLDEN = Path(__file__).resolve().parents[1] / "eval" / "golden.yaml"


def test_shipped_ontology_is_valid_and_passes_every_golden_question(service, db, ontology_dir):
    assert validate_ontology(ontology_dir) == []
    score = run_golden(service, db, GOLDEN)
    assert score["accuracy"] == 1.0, [r for r in score["results"] if not r["passed"]]


def test_a_wrong_metric_definition_is_caught(db, ontology_dir):
    path = ontology_dir / "functions" / "net_revenue.yaml"
    path.write_text(path.read_text().replace(" - COALESCE({refunded_amount}, 0)", ""))  # forgets refunds
    service = OntologyService(ontology_dir, db, today=demo_data.DEMO_TODAY)
    score = run_golden(service, db, GOLDEN)
    failed = [r["id"] for r in score["results"] if not r["passed"]]
    assert failed == ["net-revenue-by-region-90d"]


def test_validation_flags_a_function_that_references_a_missing_property(ontology_dir):
    path = ontology_dir / "functions" / "order_count.yaml"
    path.write_text(path.read_text().replace("{order_id}", "{order_number}"))
    assert any("order_number" in p for p in validate_ontology(ontology_dir))


def test_cli_eval_blocks_when_accuracy_drops_below_the_baseline(db, ontology_dir, tmp_path, capsys):
    import shutil
    branch = Path(shutil.copytree(ontology_dir, tmp_path / "branch"))
    fn = branch / "functions" / "net_revenue.yaml"
    fn.write_text(fn.read_text().replace(" - COALESCE({refunded_amount}, 0)", ""))
    common = ["--db", str(db), "--ops", str(tmp_path / "ops.db"), "--golden", str(GOLDEN)]
    assert main(["eval", "--ontology", str(ontology_dir), *common, "--baseline", str(ontology_dir)]) == 0
    assert main(["eval", "--ontology", str(branch), *common, "--baseline", str(ontology_dir)]) == 1
    assert "BLOCKED" in capsys.readouterr().out
