"""Start the voice server in its own Python 3.12 environment (made by `uv`, cached): Kokoro needs onnxruntime, which has no build for
the Python Gardener itself runs on. Replaces this process, so launchd supervises the server directly."""
import os, shutil, sys
from pathlib import Path

DEPS = ["kokoro-onnx>=0.6.1", "numpy>=2"]


def main() -> int:
    uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
    if not Path(uv).exists():
        print("the speech plugin needs `uv` (brew install uv)", file=sys.stderr)
        return 1
    server = str(Path(__file__).with_name("server.py"))
    cmd = [uv, "run", "--quiet", "--no-project", "--python", "3.12", *(a for d in DEPS for a in ("--with", d)), "python", "-I", server]
    os.execv(uv, cmd)


if __name__ == "__main__":
    sys.exit(main())
