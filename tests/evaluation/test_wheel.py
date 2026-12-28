import subprocess
from pathlib import Path
from zipfile import ZipFile


def test_wheel_includes_evaluation(tmp_path: Path) -> None:
    subprocess.run(  # noqa: S603
        ["uv", "build", "--offline", "--wheel", "--out-dir", str(tmp_path)],  # noqa: S607
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        timeout=60,
    )
    (wheel,) = tmp_path.glob("*.whl")
    with ZipFile(wheel) as archive:
        for module in (
            "__init__",
            "application",
            "domain",
            "persona",
            "revision",
            "scoring",
            "til",
            "wire",
            "workflow",
        ):
            assert f"reelforge/evaluation/{module}.py" in archive.namelist()
