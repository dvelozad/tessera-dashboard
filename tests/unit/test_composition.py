"""Composition derived from a LAMMPS data file."""

from pathlib import Path

from mddatalake.utils.composition import lammps_composition

DATA = """LAMMPS data file

5 atoms
2 atom types

-10 10 xlo xhi

Masses

1 12.011
2 1.008

Atoms # full

1 1 1 0.0 1.0 1.0 1.0
2 1 1 0.0 1.0 1.0 1.0
3 1 2 0.0 1.0 1.0 1.0
4 1 2 0.0 1.0 1.0 1.0
5 1 2 0.0 1.0 1.0 1.0
"""

FROZEN = """LAMMPS data file

4 atoms
2 atom types

-10 10 xlo xhi

Masses

1 12.011
2 1000000000.0

Atoms # full

1 1 1 0.0 0.0 0.0 0.0
2 1 1 0.0 1.0 0.0 0.0
3 1 2 0.0 2.0 0.0 0.0
4 1 2 0.0 3.0 0.0 0.0
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "data.input"
    path.write_text(text)
    return path


def test_hill_order_and_counts(tmp_path: Path):
    # Carbon first, then hydrogen, counts omitted when one.
    assert lammps_composition(_write(tmp_path, DATA)) == "C2H3"


def test_frozen_sites_are_named_not_hidden_as_unknown(tmp_path: Path):
    """A mass of 1e9 is a frozen group, not an element."""
    formula = lammps_composition(_write(tmp_path, FROZEN))
    assert formula.startswith("C2")
    assert "frozen sites" in formula
    assert "X" not in formula


def test_unreadable_file_returns_none(tmp_path: Path):
    assert lammps_composition(_write(tmp_path, "not a data file\n")) is None
