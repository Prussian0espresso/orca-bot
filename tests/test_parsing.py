"""Parsing of ORCA output, .inp, .xyz and .hess files."""
import textwrap

import pytest

OPT_FREQ_OUT = textwrap.dedent("""\
                        *****************
                        * O   R   C   A *
                        *****************
    ---------------------------------------------------
                    GEOMETRY OPTIMIZATION CYCLE   1
    ---------------------------------------------------
    FINAL SINGLE POINT ENERGY      -76.300000000000
              Energy change      -0.0010000000     0.0000050000      NO
              RMS gradient        0.0020000000     0.0001000000      NO
    ---------------------------------------------------
                    GEOMETRY OPTIMIZATION CYCLE   2
    ---------------------------------------------------
    FINAL SINGLE POINT ENERGY      -76.400000000000
              Energy change      -0.0000010000     0.0000050000      YES
              RMS gradient        0.0000200000     0.0001000000      YES
                        ***********************HURRAY********************
                        ***        THE OPTIMIZATION HAS CONVERGED     ***
                        *************************************************
    -----------------------
    VIBRATIONAL FREQUENCIES
    -----------------------
       6:      -120.50 cm**-1 ***imaginary mode***
       7:      1600.00 cm**-1
    Final Gibbs free energy         ...    -76.380000 Eh
                                 ****ORCA TERMINATED NORMALLY****
""")


def test_out_parser_opt_freq(ob, tmp_path):
    out = tmp_path / "h2o.out"
    out.write_text(OPT_FREQ_OUT)
    p = ob.OutParser(str(out)).update()
    assert p.cycle == 2
    assert p.energies == [-76.3, -76.4]
    assert p.energy == -76.4
    assert p.opt_converged and p.normal
    assert not p.scf_failed and not p.opt_maxcycles
    assert p.imag == 1 and p.imag_freqs == [-120.5]
    assert p.gibbs == pytest.approx(-76.38)
    assert p.conv["Energy change"] == (pytest.approx(-1e-6), True)


def test_out_parser_is_incremental(ob, tmp_path):
    out = tmp_path / "a.out"
    lines = OPT_FREQ_OUT.splitlines(keepends=True)
    half = len(lines) // 2
    out.write_text("".join(lines[:half]))
    p = ob.OutParser(str(out)).update()
    assert not p.normal
    with open(out, "a") as f:
        f.write("".join(lines[half:]))
    p.update()
    assert p.normal and p.energy == -76.4
    out.write_text("short\n")          # the file is rewritten (recompute)
    p.update()
    assert p.energies == [] and not p.normal


def test_out_parser_failures(ob, tmp_path):
    out = tmp_path / "bad.out"
    out.write_text("GEOMETRY OPTIMIZATION CYCLE   7\n"
                   "The optimization did not converge but reached the maximum number of\n"
                   "SCF NOT CONVERGED AFTER 125 CYCLES\n"
                   "ORCA finished by error termination in SCF\n")
    p = ob.OutParser(str(out)).update()
    assert p.cycle == 7 and p.opt_maxcycles and p.scf_failed
    assert p.errors and "error termination" in p.errors[0]


def test_orca_finished_ok(ob, tmp_path):
    good, bad = tmp_path / "g.out", tmp_path / "b.out"
    good.write_text("x\n" * 100000 + "****ORCA TERMINATED NORMALLY****\n")
    bad.write_text("ORCA finished by error termination\n")
    assert ob.orca_finished_ok(str(good))
    assert not ob.orca_finished_ok(str(bad))
    assert not ob.orca_finished_ok(str(tmp_path / "missing.out"))


@pytest.mark.parametrize("keywords, expected", [
    ("! B3LYP def2-SVP Opt Freq", {"opt", "freq"}),
    ("! r2SCAN-3c TightOpt", {"opt"}),
    ("! wB97X-D3 def2-TZVP OptTS NumFreq", {"opt", "freq", "ts"}),
    ("! HF def2-SVP", set()),
    ("! B3LYP def2-SVP Optimal", set()),     # a keyword inside another word does not count
])
def test_inp_job_types(ob, tmp_path, keywords, expected):
    inp = tmp_path / "m.inp"
    inp.write_text(f"{keywords}\n* xyz 0 1\nH 0 0 0\nH 0 0 0.74\n*\n")
    assert ob.inp_job_types(str(inp)) == expected


def test_read_xyz_atoms(ob, tmp_path):
    xyz = tmp_path / "h2.xyz"
    xyz.write_text("2\ncomment\nH 0.0 0.0 0.0\nH 0.0 0.0 0.74\n")
    assert ob.read_xyz_atoms(str(xyz)) == [("H", 0.0, 0.0, 0.0), ("H", 0.0, 0.0, 0.74)]
    xyz.write_text("3\ncomment\nH 0 0 0\n")
    with pytest.raises(ValueError):
        ob.read_xyz_atoms(str(xyz))


HESS = textwrap.dedent("""\
    $orca_hessian_file

    $vibrational_frequencies
    6
        0      -150.000000
        1         0.000000
        2         0.000000
        3         0.000000
        4         0.000000
        5      1000.000000

    $normal_modes
    6 6
                      0          1          2          3          4          5
          0       0.500000   0.000000   0.000000   0.000000   0.000000   0.000000
          1       0.000000   0.000000   0.000000   0.000000   0.000000   0.000000
          2       0.000000   0.000000   0.000000   0.000000   0.000000   0.000000
          3      -0.500000   0.000000   0.000000   0.000000   0.000000   0.000000
          4       0.000000   0.000000   0.000000   0.000000   0.000000   0.000000
          5       0.000000   0.000000   0.000000   0.000000   0.000000   0.000000

    #
    # The atoms: label  mass x y z (in bohrs)
    #
    $atoms
    2
     H     1.0080     0.000000     0.000000     0.000000
     H     1.0080     0.000000     0.000000     1.400000

    $end
""")


def test_read_hess_and_displacement(ob, tmp_path):
    hess = tmp_path / "m.hess"
    hess.write_text(HESS)
    freqs, modes, atoms = ob.read_hess(str(hess))
    assert freqs[0] == -150.0 and len(freqs) == 6
    assert modes[0][0] == 0.5 and modes[3][0] == -0.5
    assert atoms[1][3] == pytest.approx(1.4 * ob.BOHR_A)

    new_atoms, ifreqs = ob.displaced_geometry(str(hess))
    assert ifreqs == [-150.0]
    # the most mobile atom moves by exactly IMAG_STEP
    shift = max(abs(n[1] - o[1]) for n, o in zip(new_atoms, atoms))
    assert shift == pytest.approx(ob.IMAG_STEP)


def test_displacement_respects_imagcut(ob, tmp_path):
    hess = tmp_path / "m.hess"
    hess.write_text(HESS)
    ob.manager.settings["imagcut"] = 200
    with pytest.raises(ValueError):
        ob.displaced_geometry(str(hess))
