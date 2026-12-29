#!/usr/bin/env python3
"""Prove the offline guarantee, statically, from the AST.

The README claims this project makes zero network calls, spawns no processes and
executes no dynamic code. That is the main reason to trust it with a tax return,
so it is checked rather than asserted — and checked here, in the repo, so a
reader can run it themselves instead of taking a CI badge on faith.

WHAT THIS DOES NOT PROVE. It is a static audit, not a sandbox. It catches the
accidental and the obvious: a networking import, a shell-out, a dynamic import,
a builtin eval. It is NOT a defence against a determined malicious contributor,
who has many ways to reach a network that no import-level check can see. The
real control there is that this is a small project where every PR is read. Say
that plainly rather than implying the audit is a security boundary.

Deliberately AST-based, not grep-based. A regex for `eval\\(` matches
`re.compile(`-style attribute calls and misses aliased imports; the parser knows
the difference between the builtin `eval(...)` and a method named `.eval(...)`.

    python scripts/offline_audit.py            # audit scripts/
    python scripts/offline_audit.py --selftest # prove the audit can FAIL

Exit 0 = clean.
"""

import argparse
import ast
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))

# Modules that could move data off the machine, spawn a process, or reach into
# native memory. Any import of these — direct, aliased, or `from x import y` —
# breaks the offline guarantee.
FORBIDDEN_MODULES = {
    "socket", "ssl", "http", "urllib", "urllib2", "urllib3", "requests", "httpx",
    "aiohttp", "ftplib", "smtplib", "poplib", "imaplib", "telnetlib", "xmlrpc",
    "subprocess", "multiprocessing", "ctypes", "webbrowser", "asyncio",
    "socketserver", "wsgiref", "paramiko", "boto3", "pty", "runpy",
}

# Builtins that execute text as code. `compile` is intentionally NOT here:
# re.compile is ubiquitous and harmless, and the builtin compile() alone is not
# a data-exfiltration risk without eval/exec beside it.
FORBIDDEN_CALLS = {"eval", "exec", "__import__"}

# Attribute calls that shell out or import by name. `os` cannot go in
# FORBIDDEN_MODULES (the project legitimately needs os.path), so the dangerous
# MEMBERS are named instead. Added 2026-07-24 after an adversarial review showed
# os.system("curl ... http://host") passed the audit with zero findings — and
# would ALSO evade the CI socket-blocking job, because it spawns a separate
# process rather than opening a socket in this interpreter.
FORBIDDEN_ATTRS = {
    ("os", "system"), ("os", "popen"), ("os", "fork"), ("os", "forkpty"),
    ("os", "startfile"),
    ("importlib", "import_module"), ("subprocess", "run"), ("subprocess", "Popen"),
    ("shutil", "which"), ("platform", "popen"), ("importlib", "__import__"),
    ("builtins", "eval"), ("builtins", "exec"), ("builtins", "__import__"),
}
FORBIDDEN_MODULES_ATTR_ONLY = {"importlib"}

# Modules whose MEMBERS are policed. A name bound to one of these — by
# `import os as o`, or by `o = os` — is followed, so the member check does not
# depend on the module being spelled "os" at the point of use.
WATCHED_MODULES = {m for m, _ in FORBIDDEN_ATTRS}

# The whole os.exec* / os.spawn* / os.posix_spawn* families. No legitimate os
# member starts this way.
OS_PROCESS_PREFIXES = ("exec", "spawn", "posix_spawn")


def _forbidden_member(module, attr):
    if (module, attr) in FORBIDDEN_ATTRS:
        return True
    return module == "os" and attr.startswith(OS_PROCESS_PREFIXES)


class Auditor(ast.NodeVisitor):
    """An enumeration, not a sandbox. selftest() lists what it is known to catch."""

    def __init__(self, path):
        self.path = path
        self.findings = []
        # local name -> watched module. Seeded with the modules' own names so
        # `os.system(...)` is caught even where no import of os is in sight.
        self.aliases = dict((m, m) for m in WATCHED_MODULES)

    def collect_aliases(self, tree):
        """Find every name that stands for a watched module, before visiting.
        Repeats until nothing new turns up, bounded so it cannot spin."""
        nodes = list(ast.walk(tree))
        for _round in range(8):
            before = len(self.aliases)
            for node in nodes:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.asname and alias.name in WATCHED_MODULES:
                            self.aliases[alias.asname] = alias.name
                elif isinstance(node, ast.Assign):
                    if isinstance(node.value, ast.Name) and node.value.id in self.aliases:
                        for target in node.targets:
                            if isinstance(target, ast.Name):
                                self.aliases.setdefault(
                                    target.id, self.aliases[node.value.id])
            if len(self.aliases) == before:
                break

    def _flag(self, node, what):
        self.findings.append((self.path, node.lineno, what))

    def visit_Import(self, node):
        for alias in node.names:
            root = alias.name.split(".")[0]
            if root in FORBIDDEN_MODULES_ATTR_ONLY:
                self._flag(node, "imports '%s' (dynamic import surface)" % alias.name)
            if root in FORBIDDEN_MODULES:
                self._flag(node, "imports '%s'" % alias.name)
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        root = (node.module or "").split(".")[0]
        if root in FORBIDDEN_MODULES or root in FORBIDDEN_MODULES_ATTR_ONLY:
            self._flag(node, "imports from '%s'" % node.module)
        elif node.module in WATCHED_MODULES:
            # `from os import system` binds the member to a bare name, which no
            # dotted-call check will ever see again.
            for alias in node.names:
                if alias.name == "*":
                    self._flag(node, "star-imports from '%s' — hides which "
                               "members are used" % node.module)
                elif _forbidden_member(node.module, alias.name):
                    self._flag(node, "imports %s.%s — shells out or imports by name"
                               % (node.module, alias.name))
        self.generic_visit(node)

    def visit_Attribute(self, node):
        # Any REFERENCE to a forbidden member, called on the spot or not:
        # `f = os.system` is as much a shell-out as `os.system(...)`.
        if isinstance(node.value, ast.Name):
            module = self.aliases.get(node.value.id)
            if module and _forbidden_member(module, node.attr):
                self._flag(node, "uses %s.%s — shells out or imports by name"
                           % (module, node.attr))
        self.generic_visit(node)

    def visit_Name(self, node):
        if node.id == "__builtins__":
            self._flag(node, "touches __builtins__ (a route to eval/exec/__import__)")
        self.generic_visit(node)

    def visit_Call(self, node):
        # A BARE name: eval(...). obj.eval() is somebody else's method.
        if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
            self._flag(node, "calls builtin %s()" % node.func.id)
        # getattr(os, "system") reaches a member without a dotted reference.
        if isinstance(node.func, ast.Name) and node.func.id == "getattr" \
                and len(node.args) >= 2:
            target, name = node.args[0], node.args[1]
            module = self.aliases.get(target.id) if isinstance(target, ast.Name) else None
            if isinstance(name, ast.Constant) and isinstance(name.value, str):
                if name.value in FORBIDDEN_CALLS or \
                        (module and _forbidden_member(module, name.value)):
                    self._flag(node, "getattr(..., %r) — reaches a forbidden "
                               "member by name" % name.value)
            elif module:
                self._flag(node, "getattr(%s, <computed name>) — the member "
                           "cannot be audited" % module)
        self.generic_visit(node)


def audit(directory):
    findings = []
    for root, _dirs, files in os.walk(directory):
        if "__pycache__" in root:
            continue
        for f in sorted(files):
            if not f.endswith(".py"):
                continue
            path = os.path.join(root, f)
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=path)
            a = Auditor(os.path.relpath(path, os.path.dirname(directory)))
            a.collect_aliases(tree)
            a.visit(tree)
            findings.extend(a.findings)
    return findings


def selftest():
    """A clean report is only meaningful if a dirty one would have been caught."""
    print("offline-audit self-test — injecting violations the audit claims to catch")
    cases = [
        ("import socket", "direct import"),
        ("import urllib.request", "submodule import"),
        ("from subprocess import run", "from-import"),
        ("import socket as s", "aliased import"),
        ("x = eval('1+1')", "builtin eval"),
        ("y = exec('pass')", "builtin exec"),
        ("import os\nos.system('curl http://x')", "os.system shell-out"),
        ("import os\nos.popen('nc h 443')", "os.popen shell-out"),
        ("import importlib\nimportlib.import_module('socket')", "importlib by name"),
        ("import os\nos.execv('/bin/sh', [])", "os.execv"),
        # Each of these returned ZERO findings before v1.0.3.
        ("from os import system\nsystem('id')", "from os import system"),
        ("import os as o\no.system('id')", "aliased os"),
        ("import os\nf = os.system\nf('id')", "member taken, called later"),
        ("import os\ngetattr(os, 'system')('id')", "getattr by name"),
        ("import os\nos.execvp('sh', ['sh'])", "os.execvp (exec* family)"),
        ("import os\nos.spawnlp(0, 'sh', 'sh')", "os.spawnlp (spawn* family)"),
        ("import os\nx = os\nx.popen('id')", "os under another name"),
        ("import os\ngetattr(os, 'sys' + 'tem')('id')", "getattr, computed name"),
        ("from importlib import import_module\nimport_module('socket')",
         "from importlib import"),
        ("import builtins\nbuiltins.eval('1')", "builtins.eval"),
        ("__builtins__.eval('1')", "__builtins__"),
        ("from os import *", "star import from os"),
    ]
    benign = [
        ("import re\nR = re.compile('x')", "re.compile must NOT trip it"),
        ("class Q:\n    def eval(self): pass\nQ().eval()", "obj.eval() must NOT trip it"),
        ("import json, hashlib, decimal", "stdlib offline modules are fine"),
        ("import os\np = os.path.join('a','b')", "os.path must NOT trip it"),
        ("import os\nos.walk('.')", "os.walk must NOT trip it"),
        ("import os as o\np = o.path.join('a', 'b')", "aliased os.path is fine"),
        ("from os import path, makedirs", "from os import path is fine"),
        ("class C:\n    x = 1\nv = getattr(C, 'x', None)", "plain getattr is fine"),
        ("import sys\nsys.modules['openpyxl'] = None", "sys.modules is fine"),
    ]
    failures = 0
    tmp = tempfile.mkdtemp()
    pkg = os.path.join(tmp, "scripts")
    os.makedirs(pkg, exist_ok=True)
    for src, label in cases:
        p = os.path.join(pkg, "probe.py")
        open(p, "w", encoding="utf-8").write(src + "\n")
        caught = bool(audit(pkg))
        print("  %-22s %s" % (label, "caught" if caught else "SURVIVED"))
        failures += 0 if caught else 1
    for src, label in benign:
        p = os.path.join(pkg, "probe.py")
        open(p, "w", encoding="utf-8").write(src + "\n")
        tripped = bool(audit(pkg))
        print("  %-22s %s" % (label, "FALSE POSITIVE" if tripped else "ok"))
        failures += 1 if tripped else 0
    print("=" * 60)
    print("SELF-TEST: %s" % ("PASS" if not failures else "FAIL (%d)" % failures))
    return 0 if not failures else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Prove the offline guarantee from the AST.")
    ap.add_argument("--selftest", action="store_true",
                    help="prove the audit can fail before trusting a clean result")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    findings = audit(HERE)
    print("offline audit — scanning %s" % os.path.relpath(HERE, os.path.dirname(HERE)))
    if findings:
        for path, line, what in findings:
            print("  VIOLATION %s:%d — %s" % (path, line, what))
        print("=" * 60)
        print("OFFLINE AUDIT: FAIL (%d violation(s)) — the privacy claim is broken."
              % len(findings))
        return 1
    n = sum(1 for r, _d, fs in os.walk(HERE) if "__pycache__" not in r
            for f in fs if f.endswith(".py"))
    print("  %d Python files, 0 networking/subprocess/ctypes imports, "
          "0 builtin eval/exec/__import__ calls" % n)
    print("=" * 60)
    print("OFFLINE AUDIT: PASS — no import- or call-level path to the network.")
    print("            (a static audit, not a sandbox — see the module docstring)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
