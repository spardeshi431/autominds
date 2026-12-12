from pathlib import Path

import pytest

from autominds.workspace.testparse import clear_reports, parse_test_output

FIX = Path(__file__).parent / "fixtures" / "testoutput"


@pytest.mark.parametrize(
    "fixture,expected,source",
    [
        ("pytest.txt", (5, 2, 0), "pytest"),
        ("jest.txt", (3, 1, 0), "jest"),
        ("vitest.txt", (4, 1, 0), "vitest"),
        ("mocha.txt", (3, 1, 0), "mocha"),
        ("go.jsonl", (2, 1, 0), "go"),
        ("unittest.txt", (2, 1, 1), "unittest"),
        ("unittest_quiet.txt", (2, 1, 1), "unittest"),
    ],
)
def test_parse_summaries(fixture, expected, source):
    r = parse_test_output((FIX / fixture).read_text(), 1)
    assert (r.passed, r.failed, r.errors) == expected
    assert r.parsed_from == source
    assert r.total == r.passed + r.failed + r.errors + r.skipped


def test_pytest_failing_ids():
    r = parse_test_output((FIX / "pytest.txt").read_text(), 1)
    assert r.failing == ["tests/test_calc.py::test_div", "tests/test_io.py::test_read[a b]"]


def test_go_failing_ids():
    r = parse_test_output((FIX / "go.jsonl").read_text(), 1)
    assert r.failing == ["TestDiv"]


def test_pytest_errors_and_skipped():
    out = "FAILED t.py::a - x\nERROR t.py::b\n1 failed, 1 error, 2 skipped, 3 passed in 1s"
    r = parse_test_output(out, 1)
    assert (r.passed, r.failed, r.errors, r.skipped, r.total) == (3, 1, 1, 2, 7)
    assert r.failing == ["t.py::a", "t.py::b"]


def test_parse_junit_sums_files_and_lists_failing(tmp_path):
    rep = tmp_path / "target" / "surefire-reports"
    rep.mkdir(parents=True)
    xml = (FIX / "junit.xml").read_text()
    (rep / "a.xml").write_text(xml)
    (rep / "b.xml").write_text(xml.replace("test_x", "test_y"))
    (rep / "bad.xml").write_text("<not xml")
    r = parse_test_output("garbage", 1, tmp_path, "target/surefire-reports/*.xml")
    assert r.parsed_from == "junit"
    assert (r.passed, r.failed, r.errors, r.skipped, r.total) == (2, 2, 0, 2, 6)
    assert r.failing == ["tests/test_a.py::test_x", "tests/test_a.py::test_y"]


def test_junit_error_and_empty_classname(tmp_path):
    (tmp_path / "j.xml").write_text(
        '<testsuite><testcase name="n1"><error/></testcase>'
        '<testcase name="n2" file="f.py"><failure/></testcase></testsuite>'
    )
    r = parse_test_output("", 1, tmp_path, "j.xml")
    assert (r.failed, r.errors) == (1, 1)
    assert r.failing == ["n1", "f.py::n2"]


def test_junit_unparseable_falls_back_to_regex(tmp_path):
    (tmp_path / "j.xml").write_text("nope")
    r = parse_test_output((FIX / "mocha.txt").read_text(), 1, tmp_path, "j.xml")
    assert r.parsed_from == "mocha"


def test_exit_code_fallback():
    r = parse_test_output("nothing useful", 1)
    assert (r.failed, r.total, r.parsed_from, r.exit_code) == (1, 1, "exit_code", 1)
    r = parse_test_output("nothing useful", 0)
    assert (r.passed, r.total, r.failed) == (1, 1, 0)


def test_clear_reports(tmp_path):
    (tmp_path / ".autominds").mkdir()
    f = tmp_path / ".autominds" / "junit.xml"
    f.write_text("<x/>")
    clear_reports(tmp_path, ".autominds/junit.xml")
    assert not f.exists()
    clear_reports(tmp_path, None)
    clear_reports(tmp_path, ".autominds/junit.xml")


def test_pytest_ids_ignore_captured_log_lines():
    out = ("FAILED t.py::a - assert 0\nERROR    root:t.py:3 boom\n"
           "ERROR tests/test_x.py - ImportError\n1 failed, 1 error in 0.1s")
    assert parse_test_output(out, 1).failing == ["t.py::a", "tests/test_x.py"]


def test_empty_junit_falls_through(tmp_path):
    (tmp_path / "j.xml").write_text('<testsuite tests="0"/>')
    r = parse_test_output("no tests ran in 0.01s", 5, tmp_path, "j.xml")
    assert r.failed >= 1 and r.parsed_from != "junit"


def test_ansi_stripped():
    out = "\x1b[32m  3 passing\x1b[0m (5ms)\n\x1b[31m  1 failing\x1b[0m\n"
    r = parse_test_output(out, 1)
    assert (r.passed, r.failed, r.parsed_from) == (3, 1, "mocha")


def test_clear_reports_ignores_unsafe_globs(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "x"
    outside.mkdir()
    (outside / "keep.xml").write_text("<x/>")
    clear_reports(repo, "/etc/*")
    clear_reports(repo, "../x/*")
    assert (outside / "keep.xml").exists()
    res = parse_test_output("", 0, repo, "../x/*.xml")
    assert res.parsed_from == "exit_code"


def test_unittest_failing_ids_and_skipped():
    for name in ("unittest.txt", "unittest_quiet.txt"):
        r = parse_test_output((FIX / name).read_text(), 1)
        assert r.failing == ["test_calc.CalcTest.test_io", "test_calc.CalcTest.test_div"]
        assert (r.skipped, r.total) == (1, 5)


def test_unittest_all_ok_with_warnings_between_results():
    out = ("test_a (t.T.test_a) ... /usr/lib/python3.12/unittest/case.py:589: ResourceWarning: "
           "unclosed <socket.socket fd=3>\n  if method() is not None:\nok\n\n" + "-" * 70 +
           "\nRan 21 tests in 8.088s\n\nOK\n")
    r = parse_test_output(out, 0)
    assert (r.parsed_from, r.passed, r.total, r.failing) == ("unittest", 21, 21, [])
    r = parse_test_output("Ran 4 tests in 0.010s\n\nOK (skipped=1)\n", 0)
    assert (r.passed, r.skipped, r.total) == (3, 1, 4)


def test_unittest_old_style_ids():
    out = ("=" * 70 + "\nFAIL: test_div (test_calc.CalcTest)\n" + "-" * 70 +
           "\nRan 2 tests in 0.001s\n\nFAILED (failures=1)\n")
    r = parse_test_output(out, 1)
    assert r.failing == ["test_calc.CalcTest.test_div"] and (r.passed, r.failed) == (1, 1)


def test_unittest_no_tests_ran_with_failing_exit_falls_back():
    out = "\n" + "-" * 70 + "\nRan 0 tests in 0.000s\n\nNO TESTS RAN\n"
    r = parse_test_output(out, 5)
    assert (r.parsed_from, r.failed) == ("exit_code", 1)


def test_readable_output_unwraps_go_test_json():
    from autominds.workspace.testparse import readable_output
    out = "\n".join([
        "# example.com/m [example.com/m.test]",
        "./x_test.go:9:2: undefined: Missing",
        '{"Time":"t","Action":"start","Package":"example.com/m"}',
        '{"ImportPath":"example.com/m","Action":"build-output","Output":"./x.go:3:1: syntax error\\n"}',
        '{"Time":"t","Action":"run","Package":"example.com/m","Test":"TestAdd"}',
        '{"Time":"t","Action":"output","Package":"example.com/m","Test":"TestAdd","Output":"    x_test.go:12: got 404, want 200\\n"}',
        '{"Time":"t","Action":"output","Package":"example.com/m","Test":"TestAdd","Output":"--- FAIL: TestAdd (0.00s)\\n"}',
        '{"Time":"t","Action":"fail","Package":"example.com/m","Test":"TestAdd","Elapsed":0}',
    ])
    text = readable_output(out)
    assert '"Action"' not in text
    assert text == ("# example.com/m [example.com/m.test]\n./x_test.go:9:2: undefined: Missing\n"
                    "./x.go:3:1: syntax error\n    x_test.go:12: got 404, want 200\n"
                    "--- FAIL: TestAdd (0.00s)\n")


def test_readable_output_leaves_other_output_alone():
    from autominds.workspace.testparse import readable_output
    out = "FAILED tests/test_x.py::test_a - assert 1 == 2\n{\"not\": \"go\"}\n1 failed in 0.1s"
    assert readable_output(out) == out


# `pnpm -r test` prefixes every line with "<package> <script>: " and prints one summary per package
PNPM_RECURSIVE_VITEST = (
    "> tankwise@1.4.0 test /repo\n> pnpm -r test\n\nScope: 2 of 3 workspace projects\n"
    "apps/api test$ vitest run\napps/web test$ vitest run\n"
    "apps/web test:  \x1b[32m✓\x1b[39m src/lib/format.test.ts \x1b[2m(\x1b[22m\x1b[2m5 tests\x1b[22m\x1b[2m)\x1b[22m\n"
    "apps/web test: \x1b[2m Test Files \x1b[22m \x1b[1m\x1b[32m4 passed\x1b[39m\x1b[22m\x1b[90m (4)\x1b[39m\n"
    "apps/web test: \x1b[2m      Tests \x1b[22m \x1b[1m\x1b[32m9 passed\x1b[39m\x1b[22m\x1b[90m (9)\x1b[39m\n"
    "apps/web test: Done\n"
    "apps/api test:  \x1b[32m✓\x1b[39m test/fleet.test.ts \x1b[2m(\x1b[22m\x1b[2m6 tests\x1b[22m\x1b[2m)\x1b[22m\n"
    "apps/api test: \x1b[2m Test Files \x1b[22m \x1b[1m\x1b[32m6 passed\x1b[39m\x1b[22m\x1b[90m (6)\x1b[39m\n"
    "apps/api test: \x1b[2m      Tests \x1b[22m \x1b[1m\x1b[32m51 passed\x1b[39m\x1b[22m\x1b[90m (51)\x1b[39m\n"
    "apps/api test: Done\n"
)


def test_vitest_pnpm_recursive_sums_every_package():
    r = parse_test_output(PNPM_RECURSIVE_VITEST, 0)
    assert (r.parsed_from, r.passed, r.failed, r.total) == ("vitest", 60, 0, 60)


def test_vitest_pnpm_recursive_counts_failures_in_any_package():
    out = ("apps/web test:       Tests  1 failed | 8 passed (9)\n"
           "apps/api test:       Tests  51 passed (51)\n")
    r = parse_test_output(out, 1)
    assert (r.parsed_from, r.passed, r.failed) == ("vitest", 59, 1)


def test_jest_pnpm_recursive_sums_every_package():
    out = ("packages/a test: Tests:       2 failed, 3 passed, 5 total\n"
           "packages/b test: Tests:       4 passed, 4 total\n")
    r = parse_test_output(out, 1)
    assert (r.parsed_from, r.passed, r.failed) == ("jest", 7, 2)
