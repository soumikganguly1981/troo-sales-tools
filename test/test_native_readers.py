"""Run: python -m pytest test/test_native_readers.py  (set PRICE_SAMPLES to a folder holding the Nov 2026 sample files)"""
import glob, os, sys
from datetime import date
import pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "hubdb"))
import native_readers as nr

SAMPLES = os.environ.get("PRICE_SAMPLES", "samples")
FILES = sorted(glob.glob(os.path.join(SAMPLES, "*")))

def test_detect():
    assert nr.detect("20261124_POW_ACQ_R.csv") == "flatfile_pow"
    assert nr.detect("20261124_GAS_REN_P_UR.csv") == "flatfile_gas"
    assert nr.detect("rate_card_261126_EDFKraken.csv") == "edf_kraken"
    assert nr.detect("BGL_quote_tool.xlsb") == "bgl_tool"
    assert nr.detect("UD_TROO_YU_E_ACQ_241126.xlsx") is None

@pytest.mark.skipif(not FILES, reason="no sample files")
@pytest.mark.parametrize("path", FILES)
def test_reads_clean(path):
    if not nr.detect(path):
        pytest.skip("not a native format")
    df = nr.read(path, supplier="TEST", today=date(2026, 11, 26))
    assert len(df) > 0
    assert nr.problems(df) == []


def test_loader_native_path():
    """The loader sends native files through native_readers and splits them by fuel and contract type."""
    import load_price_books as L
    edf = [f for f in FILES if nr.detect(f) == "edf_kraken"]
    if not edf:
        pytest.skip("no EDF sample")
    with open(edf[0], "rb") as fh:
        loads = L.process(os.path.basename(edf[0]), fh.read(), "2026-11-26")
    assert {(l[2], l[1]) for l in loads} == {("E", "ACQ"), ("E", "REN"), ("G", "ACQ"), ("G", "REN")}
    assert all(not l[7] for l in loads)
    rates = {r["rate_type"] for l in loads for r in l[3]}
    assert rates <= {"single", "daynight", "ew", "ewn"}


def test_flatfile_needs_supplier_code():
    import load_price_books as L
    with pytest.raises(ValueError, match="supplier code"):
        L.native_supplier("20261124_POW_ACQ_R.csv")
    assert L.native_supplier("YU_20261124_POW_ACQ_R.csv") == "Yu Energy"


def test_eco_files_dont_replace_standard():
    import load_price_books as L
    assert L.file_variant("YU_20261124_POW_ACQ_R_ECO.csv (123)") == "ECO"
    assert L.file_variant("YU_20261124_POW_ACQ_R.csv (124)") == ""


def test_industry_flat_detect_and_dates():
    import load_price_books as L
    assert nr.detect("CE_GPB_Pre-Pay_Flat_File_01-12-2026.xlsb") == "industry_flat"
    assert L.file_date("CE_GPB_Pre-Pay_Flat_File_01-12-2026.xlsb").isoformat() == "2026-12-01"


CORONA = os.environ.get("CORONA_SAMPLE", "")


@pytest.mark.skipif(not os.path.exists(CORONA), reason="no Corona sample")
def test_corona_flat_file():
    df = nr.read(CORONA)
    assert nr.problems(df) == []
    assert df.attrs["skipped"] == 19000  # EOC rows
    assert set(df["product"]) == {"Standard (pass-through)", "Fully Fixed"}
    assert df["sc_p_day"].min() == 67.0  # GBP 0.67/day -> 67p/day
    assert (df["start_from"].min(), df["start_to"].max()) == ("2026-12-15", "2028-06-30")


def test_bgl_flat_detect():
    assert nr.detect("FED_Elec_VB_Flatfile_-_Nov_2026_-_VB_V218VB.xlsx") == "bgl_flat"
    assert nr.detect("FED_Gas_VB_Flatfile_-_Nov_2026_-_VB_V218VB.xlsx") == "bgl_flat"


BGL_FLAT = os.environ.get("BGL_FLAT_SAMPLES", "")


@pytest.mark.skipif(not os.path.isdir(BGL_FLAT), reason="no BG Lite flat-file samples")
def test_bgl_flat_files():
    for path in sorted(glob.glob(os.path.join(BGL_FLAT, "FED_*_VB_*.xlsx"))):
        df = nr.read(path)
        assert nr.problems(df) == []
        assert set(df["contract_type"]) == {"ACQ", "REN"}
        assert set(df["supplier"]) == {"BG Lite"}
    up = sorted(glob.glob(os.path.join(BGL_FLAT, "FED_Gas_BrUPG_*.xlsx")))
    if up:  # upgrade-only files have no ACQ/REN rows and are refused
        with pytest.raises(ValueError, match="upgrade"):
            nr.read(up[0])


UTILITA = os.environ.get("UTILITA_SAMPLE", "")


def test_utilita_detect():
    assert nr.detect("Europa_Flat_File_V109.xlsx") == "utilita_europa"
    assert nr.detect("Commercial_Prices_Europa_X_V109.xlsx") == "utilita_europa"
    assert nr.detect("CE_GPB_Pre-Pay_Flat_File_01-12-2026.xlsb") == "industry_flat"


@pytest.mark.skipif(not os.path.exists(UTILITA), reason="no Utilita sample")
def test_utilita_europa():
    df = nr.read(UTILITA)
    assert nr.problems(df) == []
    assert len(df) == 210  # base (uplift 0) rows only
    assert set(df["supplier"]) == {"Utilita Energy"}
    e = df[df["fuel"] == "E"]
    assert e["aq_max"].max() == 50000
    assert e[e["rate_type"] == "ew"]["profile"].isna().all()  # sold to profile classes 3 and 4
    assert set(df["term"]) == {12, 24, 36}
