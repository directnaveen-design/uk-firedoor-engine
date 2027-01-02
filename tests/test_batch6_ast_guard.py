"""AST anti-float guard for financial calculation modules."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = [
    ROOT / "app/engine/money.py",
    ROOT / "app/engine/rate_card.py",
    ROOT / "app/engine/validation_requote.py",
    ROOT / "app/engine/pipeline_aggregation.py",
]


def test_pricing_modules_do_not_reintroduce_float_arithmetic():
    violations = []
    for path in TARGETS:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "float":
                violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: float()")
            if isinstance(node, ast.BinOp):
                for child in (node.left, node.right):
                    if isinstance(child, ast.Constant) and isinstance(child.value, float):
                        violations.append(f"{path.relative_to(ROOT)}:{child.lineno}: float literal")
    assert not violations, "Pricing float violations:\n" + "\n".join(violations)
