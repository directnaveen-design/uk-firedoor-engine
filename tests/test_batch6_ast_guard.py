"""Scoped AST guard for commercial Decimal arithmetic and pricing modules."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = (
    "app/engine/money.py",
    "app/engine/rate_card.py",
    "app/engine/pipeline_aggregation.py",
    "app/engine/validation_requote.py",
    "engine_guard.py",
    "generators.py",
)

# Narrow exceptions for verified non-commercial PDF image geometry / page layout only.
# Do not add pricing, rate, markup, VAT, labour, line-total, quote, or aggregation functions.
GEOMETRY_ONLY_ALLOWLIST = {
    "engine_guard.py": {
        "validate_pdf_image_budgets",
        "_page_image_area_ratio",
        "_page_has_large_image",
        "_rendered_max_image_area_ratio",
        "smart_extract_text_and_density",
    },
    "generators.py": {
        "_draw_footer",
    },
}


def _contains_float_literal(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Constant) and isinstance(child.value, float)
        for child in ast.walk(node)
    )


class _CommercialFloatVisitor(ast.NodeVisitor):
    def __init__(self, relative_path: str):
        self.relative_path = relative_path
        self.allowed = GEOMETRY_ONLY_ALLOWLIST.get(relative_path, set())
        self.function_stack: list[str] = []
        self.violations: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node.name in self.allowed:
            return
        self.function_stack.append(node.name)
        self.generic_visit(node)
        self.function_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        if node.name in self.allowed:
            return
        self.function_stack.append(node.name)
        self.generic_visit(node)
        self.function_stack.pop()

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id == "float":
            fn = self.function_stack[-1] if self.function_stack else "<module>"
            self.violations.append(f"{self.relative_path}:{node.lineno}: float() in {fn}")
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if _contains_float_literal(node.left) or _contains_float_literal(node.right):
            fn = self.function_stack[-1] if self.function_stack else "<module>"
            self.violations.append(f"{self.relative_path}:{node.lineno}: float arithmetic literal in {fn}")
        self.generic_visit(node)


def test_commercial_modules_do_not_reintroduce_binary_float_math():
    violations: list[str] = []
    for relative_path in TARGETS:
        path = ROOT / relative_path
        visitor = _CommercialFloatVisitor(relative_path)
        visitor.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        violations.extend(visitor.violations)
    assert not violations, "Commercial float violations:\n" + "\n".join(violations)


def test_geometry_allowlist_contains_no_commercial_helpers():
    forbidden_tokens = ("price", "rate", "markup", "vat", "labour", "total", "quote", "aggregate")
    for relative_path, names in GEOMETRY_ONLY_ALLOWLIST.items():
        for name in names:
            assert not any(token in name.casefold() for token in forbidden_tokens), (
                f"Commercial helper must never be allowlisted: {relative_path}:{name}"
            )
