import ast
from collections.abc import Iterator
from typing import Any

from flake8_simplify.registry import Violation, rule
from flake8_simplify.utils import (
    get_if_body_pairs,
    get_parent,
    get_returned_bool,
    is_body_same,
    negate_source,
    to_source,
)


def _is_main_check(test: ast.expr) -> bool:
    """Check for ``__name__ == "__main__"``."""
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


def _get_single_name_assign(
    body: list[ast.stmt],
) -> tuple[ast.Name, ast.expr] | None:
    """Get target and value if the body is just ``name = value``."""
    if not (
        len(body) == 1
        and isinstance(body[0], ast.Assign)
        and len(body[0].targets) == 1
        and isinstance(body[0].targets[0], ast.Name)
    ):
        return None
    return body[0].targets[0], body[0].value


def _get_eq_constant_check(
    test: ast.expr,
) -> tuple[ast.Name, ast.Constant] | None:
    """Get the name and the constant of ``name == constant``."""
    if (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
    ):
        return test.left, test.comparators[0]
    return None


def _is_lookup(expr: ast.expr, dict_: ast.expr, key: ast.expr) -> bool:
    """Check if ``expr`` is ``dict_[key]``."""
    return (
        isinstance(expr, ast.Subscript)
        and to_source(expr.value) == to_source(dict_)
        and to_source(expr.slice) == to_source(key)
    )


def _get_dict_lookup_branch(
    node: ast.If,
) -> tuple[ast.Name, ast.Constant, ast.expr | None] | None:
    """Get variable, key and value of ``if variable == key: return value``."""
    check = _get_eq_constant_check(node.test)
    if not (
        check and len(node.body) == 1 and isinstance(node.body[0], ast.Return)
    ):
        return None
    value = node.body[0].value
    if isinstance(value, ast.Call):
        # See https://github.com/MartinThoma/flake8-simplify/issues/113
        return None
    return check[0], check[1], value


def _dict_value_source(value: ast.expr | None) -> str:
    """Get the source of a value, with strings quoted like the dict keys."""
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return repr(value.value)
    return to_source(value)


def _assigns_to(body: list[ast.stmt], name: str) -> bool:
    """Check if any statement of the body assigns to the variable."""
    return any(
        isinstance(stmt, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == name
            for target in stmt.targets
        )
        for stmt in body
    )


@rule("SIM102", ast.If)
def get_sim102(node: ast.If) -> Iterator[Violation]:
    """Get a list of all nested if-statements without else-blocks."""
    RULE = "Use a single if-statement instead of nested if-statements"

    # ## Pattern 1
    # if a: <---
    #     if b: <---
    #         c
    is_pattern_1 = (
        node.orelse == []
        and len(node.body) == 1
        and isinstance(node.body[0], ast.If)
        and node.body[0].orelse == []
    )
    # ## Pattern 2
    # if a: < irrelevant for here
    #     pass
    # elif b:  <--- this is treated like a nested block
    #     if c: <---
    #         d

    if not is_pattern_1:
        return
    if _is_main_check(node.test):
        return
    yield Violation(node, RULE)


@rule("SIM103", ast.If)
def get_sim103(node: ast.If) -> Iterator[Violation]:
    """
    Get a list of all calls that wrap a condition to return a bool.

    if cond:
        return True
    else:
        return False

    which is

        If(
            test=Name(id='cond', ctx=Load()),
            body=[
                Return(
                    value=Constant(value=True, kind=None),
                ),
            ],
            orelse=[
                Return(
                    value=Constant(value=False, kind=None),
                ),
            ],
        ),

    """
    SIM103 = "Return the condition {cond} directly"
    if_returns = get_returned_bool(node.body)
    else_returns = get_returned_bool(node.orelse)
    if (
        if_returns is None
        or else_returns is None
        or if_returns == else_returns
    ):
        return
    cond = to_source(node.test) if if_returns else negate_source(node.test)
    yield Violation(node, SIM103.format(cond=cond))


@rule("SIM108", ast.If)
def get_sim108(node: ast.If) -> Iterator[Violation]:
    """
    Get a list of all if-elses which could be a ternary operator assignment.

        If(
            test=Name(id='a', ctx=Load()),
            body=[
                Assign(
                    targets=[Name(id='b', ctx=Store())],
                    value=Name(id='c', ctx=Load()),
                    type_comment=None,
                ),
            ],
            orelse=[
                Assign(
                    targets=[Name(id='b', ctx=Store())],
                    value=Name(id='d', ctx=Load()),
                    type_comment=None,
                ),
            ],
        ),
    """
    RULE = (
        "Use ternary operator "
        "'{assign} = {body} if {cond} else {orelse}' "
        "instead of if-else-block"
    )
    body_assign = _get_single_name_assign(node.body)
    orelse_assign = _get_single_name_assign(node.orelse)
    if not (
        body_assign
        and orelse_assign
        and body_assign[0].id == orelse_assign[0].id
    ):
        return

    target_var, body_value = body_assign
    assign = to_source(target_var)

    # It's the elif of an if-block which assigns the same variable:
    # https://github.com/MartinThoma/flake8-simplify/issues/115
    parent = get_parent(node)
    if (
        isinstance(parent, ast.If)
        and parent.orelse == [node]
        and _assigns_to(parent.body, target_var.id)
    ):
        return

    body = to_source(body_value)
    cond = to_source(node.test)
    orelse = to_source(orelse_assign[1])
    new_code = RULE.format(assign=assign, body=body, cond=cond, orelse=orelse)
    # Only suggest the ternary if the full message fits into 79 characters
    if len(f"SIM108 {new_code}") > 79:
        return
    yield Violation(node, new_code)


@rule("SIM114", ast.If)
def get_sim114(node: ast.If) -> Iterator[Violation]:
    """
    Find same bodys.

    Examples
    --------
        If(
            test=Name(id='a', ctx=Load()),
            body=[
                Expr(
                    value=Name(id='b', ctx=Load()),
                ),
            ],
            orelse=[
                If(
                    test=Name(id='c', ctx=Load()),
                    body=[
                        Expr(
                            value=Name(id='b', ctx=Load()),
                        ),
                    ],
                    orelse=[],
                ),
            ],
        ),
    """
    SIM114 = "Use logical or (({cond1}) or ({cond2})) and a single body"
    if_body_pairs = get_if_body_pairs(node)
    error_pairs = []
    for i in range(len(if_body_pairs) - 1):
        # It's not all combinations because of this:
        # https://github.com/MartinThoma/flake8-simplify/issues/70
        # #issuecomment-924074984
        ifbody1 = if_body_pairs[i]
        ifbody2 = if_body_pairs[i + 1]
        if is_body_same(ifbody1[1], ifbody2[1]):
            error_pairs.append((ifbody1, ifbody2))
    for ifbody1, ifbody2 in error_pairs:
        yield Violation(
            ifbody1[0],
            SIM114.format(
                cond1=to_source(ifbody1[0]), cond2=to_source(ifbody2[0])
            ),
        )


@rule("SIM116", ast.If)
def get_sim116(node: ast.If) -> Iterator[Violation]:
    """
    Find places where 3 or more consecutive if-statements with direct returns.

    * Each if-statement must be a check for equality with the
      same variable
    * Each if-statement must just have a "return"
    * Else must also just have a return
    """
    SIM116 = (
        "Use a dictionary lookup instead of 3+ if/elif-statements: "
        "return {ret}"
    )
    head = _get_dict_lookup_branch(node)
    if head is None:
        return
    variable = head[0]

    # Report a chain only once, at the first branch that belongs to it
    parent = get_parent(node)
    if isinstance(parent, ast.If) and parent.orelse == [node]:
        parent_branch = _get_dict_lookup_branch(parent)
        if parent_branch is not None and parent_branch[0].id == variable.id:
            return

    key_value_pairs: dict[Any, str] = {}
    else_value: str | None = None
    child: ast.If | None = node
    while child:
        branch = _get_dict_lookup_branch(child)
        if (
            branch is None
            or branch[0].id != variable.id
            or len(child.orelse) > 1
        ):
            return
        _, key, value = branch
        # A repeated key is dead code: the first matching branch wins
        key_value_pairs.setdefault(key.value, _dict_value_source(value))

        if len(child.orelse) == 1:
            if isinstance(child.orelse[0], ast.If):
                child = child.orelse[0]
            elif isinstance(child.orelse[0], ast.Return):
                else_value = to_source(child.orelse[0].value)
                child = None
            else:
                return
        else:
            child = None
    if len(key_value_pairs) < 3:
        return
    mapping = ", ".join(
        f"{key!r}: {value}" for key, value in key_value_pairs.items()
    )
    if else_value:
        ret = f"{{{mapping}}}.get({variable.id}, {else_value})"
    else:
        ret = f"{{{mapping}}}.get({variable.id})"
    yield Violation(node, SIM116.format(ret=ret))


@rule("SIM908", ast.If)
def get_sim908(node: ast.If) -> Iterator[Violation]:
    """
    Get all if-blocks which only check if a key is in a dictionary.
    """
    RULE = (
        "Use '{dictname}.get({key})' instead of "
        "'if {key} in {dictname}: {dictname}[{key}]'"
    )
    if not (
        isinstance(node.test, ast.Compare)
        and len(node.test.ops) == 1
        and isinstance(node.test.ops[0], ast.In)
        and len(node.orelse) == 0
    ):
        return

    # The body must only read that key of that dictionary. Otherwise the
    # check might be for a list or the body might do something else.
    assign = _get_single_name_assign(node.body)
    if assign is None or not _is_lookup(
        assign[1], node.test.comparators[0], node.test.left
    ):
        return

    key = to_source(node.test.left)
    dictname = to_source(node.test.comparators[0])
    yield Violation(node, RULE.format(key=key, dictname=dictname))


def _get_dict_get_parts(
    node: ast.If,
) -> tuple[ast.expr, ast.expr, ast.expr, ast.expr] | None:
    """
    Match the if-blocks that dict.get(key, default) could replace.

    Returns the key, the dictionary, the default value and the assigned
    variable.
    """
    test = node.test
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and len(node.body) == 1
        and isinstance(node.body[0], ast.Assign)
        and len(node.orelse) == 1
        and isinstance(node.orelse[0], ast.Assign)
    ):
        return None
    body, orelse = node.body[0], node.orelse[0]
    if not (
        len(body.targets) == 1
        and len(orelse.targets) == 1
        and to_source(body.targets[0]) == to_source(orelse.targets[0])
    ):
        return None

    if isinstance(test.ops[0], ast.In):
        # The if-branch reads the dict, the else-branch uses the default
        lookup, default = body, orelse
    elif isinstance(test.ops[0], ast.NotIn):
        lookup, default = orelse, body
    else:
        return None

    if not _is_lookup(lookup.value, test.comparators[0], test.left):
        return None
    # dict.get() evaluates the default eagerly, the if-block only when the
    # key is missing. Moving a call into get() would change side effects.
    if any(
        isinstance(
            child,
            (ast.Call, ast.Await, ast.Yield, ast.YieldFrom, ast.NamedExpr),
        )
        for child in ast.walk(default.value)
    ):
        return None
    return test.left, test.comparators[0], default.value, body.targets[0]


@rule("SIM401", ast.If)
def get_sim401(node: ast.If) -> Iterator[Violation]:
    """
    Get all calls that should use default values for dictionary access.

    Pattern 1
    ---------
    if key in a_dict:
        value = a_dict[key]
    else:
        value = "default"

    which is

        If(
            test=Compare(
                left=Name(id='key', ctx=Load()),
                ops=[In()],
                comparators=[Name(id='a_dict', ctx=Load())],
            ),
            body=[
                Assign(
                    targets=[Name(id='value', ctx=Store())],
                    value=Subscript(
                        value=Name(id='a_dict', ctx=Load()),
                        slice=Name(id='key', ctx=Load()),
                        ctx=Load(),
                    ),
                    type_comment=None,
                ),
            ],
            orelse=[
                Assign(
                    targets=[Name(id='value', ctx=Store())],
                    value=Constant(value='default', kind=None),
                    type_comment=None,
                ),
            ],
        ),

    Pattern 2
    ---------

        if key not in a_dict:
            value = 'default'
        else:
            value = a_dict[key]

    which is

        If(
            test=Compare(
                left=Name(id='key', ctx=Load()),
                ops=[NotIn()],
                comparators=[Name(id='a_dict', ctx=Load())],
            ),
            body=[
                Assign(
                    targets=[Name(id='value', ctx=Store())],
                    value=Constant(value='default', kind=None),
                    type_comment=None,
                ),
            ],
            orelse=[
                Assign(
                    targets=[Name(id='value', ctx=Store())],
                    value=Subscript(
                        value=Name(id='a_dict', ctx=Load()),
                        slice=Name(id='key', ctx=Load()),
                        ctx=Load(),
                    ),
                    type_comment=None,
                ),
            ],
        )

    """
    SIM401 = (
        "Use '{value} = {dict}.get({key}, {default_value})' "
        "instead of an if-block"
    )
    parts = _get_dict_get_parts(node)
    if parts is None:
        return
    key, dict_name, default_value, value_node = parts
    yield Violation(
        node,
        SIM401.format(
            key=to_source(key),
            dict=to_source(dict_name),
            default_value=to_source(default_value),
            value=to_source(value_node),
        ),
    )
