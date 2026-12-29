#!/usr/bin/env python3
"""Check the script in every page built into a Python file, as the browser
receives it (after Python's own escapes): node --check on each <script>.
A Python escape such as \\n inside a JavaScript string once broke the whole
Tx page (18 Dec 2026). Usage: tools/check-pages.py lynx_tx.py switcher.py"""
import ast, re, subprocess, sys, tempfile

bad = 0
for path in sys.argv[1:]:
    tree = ast.parse(open(path).read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "<script" in node.value:
            for k, js in enumerate(re.findall(r"<script[^>]*>(.*?)</script>", node.value, re.S)):
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                    f.write(js)
                r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
                if r.returncode:
                    bad += 1
                    print(f"{path}:{node.lineno}: script {k}:\n{r.stderr[:600]}")
print("pages OK" if not bad else f"{bad} broken script(s)")
sys.exit(1 if bad else 0)
