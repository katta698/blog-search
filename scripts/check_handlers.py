#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Each Lambda handler still reaches the end of its own job.

    python scripts/check_handlers.py

Why this exists
---------------
A helper was added to indexer/handler.py by inserting a module-level `def` in
front of the line that writes the index -- a line that lives INSIDE
lambda_handler. Python read the dedent as the end of lambda_handler and the
start of a new top-level function, so the file still parsed, ast.parse was
happy, and every linter would have been too.

What it actually produced:

    def pack_vector(vector):
        ...
        return base64.b64encode(...)

        print(f"Writing {len(records)} chunks ...")     <- unreachable
        s3.put_object(Bucket=..., Key=INDEX_KEY, ...)   <- unreachable

lambda_handler now ended after writing the summaries. The indexer ran for 192
seconds, embedded every chunk, wrote summaries.json, returned None, and
reported StatusCode 200 with no error. The chunk index was never written. On a
schedule, that is an index that silently stops tracking new posts while the
job goes on reporting success every time.

Two things are checked, both of them the shape of that bug rather than the
instance of it:

  UNREACHABLE   no statement may follow a return at the top level of a
                function. Legitimate code does not do this, and a split
                function is exactly what it looks like.
  ARRIVES       each handler must still contain the calls that are the point
                of it. The indexer has to write both the summaries and the
                chunk index; the query handler has to return a response.

Syntax checks cannot catch this: the file was valid Python throughout. Only
running the thing, or asserting what it must contain, will do it.
"""
import ast
import io
import os
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# handler file -> what lambda_handler must still reach
REQUIRED = {
    os.path.join("indexer", "handler.py"): ["SUMMARY_KEY", "INDEX_KEY"],
    os.path.join("query", "handler.py"): ["_resp"],
}


def unreachable(tree):
    """Top-level statements that follow a return inside a function."""
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for i, stmt in enumerate(node.body):
            if isinstance(stmt, ast.Return) and i < len(node.body) - 1:
                after = node.body[i + 1]
                out.append((node.name, node.lineno, after.lineno,
                            len(node.body) - i - 1))
    return out


def main():
    problems = []
    for rel, required in REQUIRED.items():
        path = os.path.join(ROOT, rel)
        src = io.open(path, encoding="utf-8").read()
        tree = ast.parse(src)

        for fn, fn_line, dead_line, n in unreachable(tree):
            problems.append(
                "%s: %d statement(s) after the return in %s() -- line %d is "
                "unreachable. A module-level def inserted inside a function "
                "splits it here and still parses."
                % (rel, n, fn, dead_line))

        handler = next((n for n in tree.body
                        if isinstance(n, ast.FunctionDef)
                        and n.name == "lambda_handler"), None)
        if handler is None:
            problems.append("%s: no lambda_handler at module level" % rel)
            continue
        names = {n.id for n in ast.walk(handler) if isinstance(n, ast.Name)}
        names |= {n.attr for n in ast.walk(handler) if isinstance(n, ast.Attribute)}
        # Follow calls made by the handler one level down, so work moved into a
        # helper still counts as reached.
        called = {n.func.id for n in ast.walk(handler)
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        for other in tree.body:
            if isinstance(other, ast.FunctionDef) and other.name in called:
                names |= {n.id for n in ast.walk(other) if isinstance(n, ast.Name)}

        for want in required:
            if want not in names:
                problems.append(
                    "%s: lambda_handler no longer reaches %s -- the work it "
                    "names is not done any more, and the function will still "
                    "return 200" % (rel, want))

        print("    %-22s lambda_handler lines %d-%d, reaches %s"
              % (rel.replace(os.sep, "/"), handler.lineno, handler.end_lineno,
                 ", ".join(required)))

    print()
    if problems:
        print("  %d PROBLEM(S)\n" % len(problems))
        for p in problems:
            print("  - %s" % p)
        print("\n  A handler that returns early still reports success.")
        return 1
    print("  Both handlers run to the end of their own work.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
