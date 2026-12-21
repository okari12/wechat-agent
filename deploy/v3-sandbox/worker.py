"""Image entry point. The disposable, unprivileged container is the isolation boundary."""
import ast
import base64
import io
import json
import os
import stat
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

OUT = Path("/work/out")
LIMIT = 4 << 20


class Capture(io.StringIO):
    def write(self, text):
        return super().write(text[:max(0, 2048 - self.tell())])


def execute(request):
    tree = ast.parse(request["code"], filename="task.py")
    output = request["outputs"]
    env = dict(request["values"])
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last = tree.body.pop()
        tree.body.append(ast.copy_location(ast.Assign([ast.Name("_answer", ast.Store())], last.value), last))
    capture = Capture()
    with redirect_stdout(capture), redirect_stderr(Capture()):
        exec(compile(ast.fix_missing_locations(tree), "task.py", "exec"), env)  # noqa: S102 - unprivileged guest entry point only
    value = env.get("_answer")
    if value is None and capture.getvalue():
        value = capture.getvalue().strip()[:1024]
    files = []
    if {p.name for p in OUT.iterdir()} != set(output):
        raise ValueError("output mismatch")
    for name in output:
        path = OUT / name
        if path.parent != OUT:
            raise ValueError("invalid name")
        with open(path, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)) as src:
            info = os.fstat(src.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= LIMIT:
                raise ValueError("invalid file")
            raw = src.read(LIMIT + 1)
            if len(raw) != info.st_size:
                raise ValueError("changed output")
        files.append(base64.b64encode(raw).decode("ascii"))
    if files and (value is None or type(value) not in (str, int, float, bool, dict, tuple, list)):
        value = {"count": len(files)}
    if len(json.dumps(value, allow_nan=False)) > 32768:
        raise MemoryError
    return {"value": value, "files": files}


def main():
    try:
        os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")
        config = Path(os.environ["MPLCONFIGDIR"])
        config.mkdir(exist_ok=True)
        (config / "matplotlibrc").write_text("font.family: WenQuanYi Zen Hei\naxes.unicode_minus: False\n")
        result = execute(json.load(sys.stdin))
    except Exception as exc:  # noqa: BLE001 - no raw exception, output path, source or stack crosses the boundary
        line = exc.lineno if isinstance(exc, SyntaxError) else 0
        frame = exc.__traceback__
        while frame:
            if frame.tb_frame.f_code.co_filename == "task.py":
                line = frame.tb_lineno
            frame = frame.tb_next
        result = {"error": type(exc).__name__, "line": line}
    sys.stdout.write(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
