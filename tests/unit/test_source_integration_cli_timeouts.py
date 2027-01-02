import argparse
import importlib
import sys

import pytest


ENTRY_POINTS = (
    "start_source_integration",
    "integrate_next_source",
    "source_integration",
    "eval_source_quality",
)


class ParsedArguments(Exception):
    """Stop at argument parsing, before any work can run."""


@pytest.fixture
def parse_at_entry_point(monkeypatch):
    original_parse = argparse.ArgumentParser.parse_args

    def stop_after_parsing(parser, *args, **kwargs):
        raise ParsedArguments(original_parse(parser, *args, **kwargs))

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", stop_after_parsing)

    def invoke(module, *flags):
        target = ["--maintenance", "check", "--source-id", "example"] if module == "source_integration" else ["--source", "Example"]
        monkeypatch.setattr(sys, "argv", [module, "--track", "demo", *target,
                                         "--today", "2030-01-15", *flags])
        importlib.import_module(module).main()

    return invoke


@pytest.mark.parametrize("module", ENTRY_POINTS)
@pytest.mark.parametrize("flag", ("--timeout-seconds", "--reviewer-timeout-seconds"))
@pytest.mark.parametrize("value", ("0", "-1"))
def test_integration_timeouts_must_be_positive(parse_at_entry_point, capsys, module, flag, value):
    with pytest.raises(SystemExit) as error:
        parse_at_entry_point(module, flag, value)
    assert error.value.code == 2
    assert f"argument {flag}: expected a positive number of seconds" in capsys.readouterr().err


@pytest.mark.parametrize("module", ENTRY_POINTS)
@pytest.mark.parametrize(("flags", "expected"), [
    ((), (20, 120)),
    (("--timeout-seconds", "7"), (7, 120)),
    (("--reviewer-timeout-seconds", "45"), (20, 45)),
    (("--timeout-seconds", "7", "--reviewer-timeout-seconds", "45"), (7, 45)),
])
def test_integration_timeout_defaults_and_overrides_are_independent(parse_at_entry_point, module, flags, expected):
    with pytest.raises(ParsedArguments) as parsed:
        parse_at_entry_point(module, *flags)
    args = parsed.value.args[0]
    assert (args.timeout_seconds, args.reviewer_timeout_seconds) == expected
