import importlib.util
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "bakeoff", Path(__file__).resolve().parent.parent / "scripts" / "bakeoff.py")
bakeoff = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bakeoff)

XML = ('<testsuite><testcase classname="A" name="a"/><testcase classname="A" name="b"/>'
       '<testcase classname="A" name="c"><failure/></testcase></testsuite>')


def test_maven_hidden_counts_come_from_surefire_reports(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    reports = tmp_path / "target" / "surefire-reports"
    reports.mkdir(parents=True)
    (reports / "TEST-A.xml").write_text(XML)
    assert bakeoff.parse_hidden(tmp_path, "", 1) == (2, 3)


def test_unparsable_output_is_zero_zero(tmp_path):
    assert bakeoff.parse_hidden(tmp_path, "", 0) == (0, 0)


def test_pytest_text_is_parsed(tmp_path):
    assert bakeoff.parse_hidden(tmp_path, "3 passed, 1 failed in 0.5s", 1) == (3, 4)
