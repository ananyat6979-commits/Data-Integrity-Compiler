from __future__ import annotations

import json
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize("name", [
    "kaggle_m2a_v2_smoke", "kaggle_m2a_storage_pilot", "kaggle_m2a_exact_controls",
])
def test_kaggle_notebook_code_cells_compile(name):
    notebook_path = ROOT / "experiments/kaggle_upload" / f"{name}.ipynb"
    notebook = json.loads(notebook_path.read_text(encoding="utf-8"))
    assert notebook["nbformat"] == 4
    code_cells = [cell for cell in notebook["cells"] if cell["cell_type"] == "code"]
    assert len(code_cells) >= 3
    for index, cell in enumerate(code_cells):
        compile("".join(cell["source"]), f"{notebook_path}:cell{index}", "exec")
