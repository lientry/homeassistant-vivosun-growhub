import subprocess
import sys
from importlib.metadata import distribution
from pathlib import Path


def install(requirements: Path) -> None:
    lines = requirements.read_text(encoding="utf-8").splitlines()
    (core,) = (line for line in lines if line.startswith("homeassistant=="))
    pip = [sys.executable, "-m", "pip"]
    subprocess.run([*pip, "install", "--no-deps", core], check=True)
    constraints = distribution("homeassistant").locate_file("homeassistant/package_constraints.txt")
    subprocess.run([*pip, "install", "-c", constraints, "-r", requirements], check=True)
    subprocess.run([*pip, "check"], check=True)


if __name__ == "__main__":
    install(Path(sys.argv[1] if len(sys.argv) > 1 else "requirements-dev.txt"))
