"""Options may be written before or after a subcommand and mean the same."""

import argparse

import pytest

from job_server.cli import add_commands


def parse(*argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--config")
    add_commands(parser.add_subparsers(dest="action", required=True))
    return parser.parse_args(argv)


@pytest.mark.parametrize(
    "argv, name, value",
    [
        (("jobs", "--all", "list"), "all", True),
        (("jobs", "list", "--all"), "all", True),
        (("jobs", "list"), "all", False),
        (("jobs", "--limit", "5", "list"), "limit", 5),
        (("jobs", "list", "--limit", "5"), "limit", 5),
        (("jobs", "list"), "limit", 100),
        (("jobs", "--state", "RUNNING", "list"), "state", ["RUNNING"]),
        (("jobs", "list"), "state", None),
        (("jobs", "--json", "list"), "json", True),
        (("jobs", "--json", "show", "abc"), "json", True),
        (("jobs", "show", "abc", "--json"), "json", True),
        (("jobs", "show", "abc"), "json", False),
        (("queue", "--json", "show"), "json", True),
        (("queue", "show", "--json"), "json", True),
        (("queue", "show"), "json", False),
        (("users", "--json", "list"), "json", True),
        (("devices", "--json", "list"), "json", True),
        (("devices", "list"), "json", False),
    ],
)
def test_an_option_before_the_subcommand_is_kept(argv, name, value):
    assert getattr(parse(*argv), name) == value
