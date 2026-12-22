"""Validate JSON examples against Python signatures without importing the target."""
import ast
import math
from decimal import Decimal, ROUND_HALF_UP


def matches(annotation, value):
    if annotation is None:
        return True
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return matches(annotation.left, value) or matches(annotation.right, value)
    name = ast.unparse(annotation).split("[")[0].strip("'").split(".")[-1]
    if name == "float":
        return type(value) in (int, float) and math.isfinite(value)
    types = {"str": str, "int": int, "bool": bool, "list": list, "dict": dict, "None": type(None)}
    return name == "Any" or type(value) is types.get(name)


def valid_example(job, original, example):
    fn = next(node for node in ast.parse(original).body
              if isinstance(node, ast.FunctionDef) and node.name == job["fn"])
    args = fn.args
    positional = args.posonlyargs + args.args
    values = example["args"]
    if (len(values) < len(positional) - len(args.defaults)
            or (not args.vararg and len(values) > len(positional))
            or any(default is None for default in args.kw_defaults)):
        return False
    if not all(matches(param.annotation, value) for param, value in zip(positional, values)):
        return False
    return "expected" not in example or matches(fn.returns, example["expected"])


def pricing_example(job, values):
    """Independent reference for the documented development fixture's monetary rules."""
    if job.get("module") != "pricing.calculator":
        return None
    if not isinstance(values, list) or not 2 <= len(values) <= 4:
        return None
    if any(type(x) not in (int, float) or not 0 <= x <= 1_000_000 for x in values):
        return None
    def cents(x):
        return x.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    def discounted(price, percent):
        return cents(price * (100 - percent) / 100)
    args = [Decimal(str(x)) for x in values]
    price, second = args[:2]
    if job["fn"] == "apply_percentage_discount" and len(args) == 2 and second <= 100:
        result = discounted(price, second)
    elif job["fn"] == "calculate_bulk_total" and type(values[1]) is int:
        threshold = args[2] if len(args) >= 3 else 10
        percent = args[3] if len(args) == 4 else 10
        if threshold <= 0 or percent > 100:
            return None
        total = cents(price * second)
        result = discounted(total, percent) if second >= threshold else total
    elif job["fn"] == "calculate_line_total" and type(values[1]) is int:
        discount, rate = (args + [Decimal(0)] * (4-len(args)))[2:]
        if discount > 100 or rate > 1:
            return None
        net = discounted(cents(price * second), discount)
        result = net + cents(net * rate)
    else:
        return None
    return {"args": values, "expected": float(result)}
