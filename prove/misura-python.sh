# Funzioni lunghe o intricate e righe oltre 200 caratteri, nel Python. Uso: zsh prove/misura-python.sh
cd "${0:h}/.."
F=(sorgenti/*.py sorgenti/fonti/**/*.py plugin_esempio/*.py costruisci.py prove/*.py)
ruff check --no-cache --isolated --target-version py311 --select C901,PLR0913 --config 'lint.mccabe.max-complexity=15' --config 'lint.pylint.max-args=7' --output-format concise $F
python3 - $F <<'PY'
import ast, sys
for f in sys.argv[1:]:
    testo = open(f).read()
    for n in ast.walk(ast.parse(testo)):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.end_lineno - n.lineno + 1 > 50:
            print(f"{f}:{n.lineno}: {n.name} lunga {n.end_lineno - n.lineno + 1} righe")
    for i, r in enumerate(testo.split("\n"), 1):
        if len(r) > 200:
            print(f"{f}:{i}: riga di {len(r)} caratteri")
PY
