from sharpit.engine.collectors.sideeffects.wording import OTHER, SEEN_ONCE, detail


def test_an_argument_of_a_named_command() -> None:
    assert detail("command", "name", "convert, argument 1", True) == (
        "Request input reached this command unchanged: the value of `name` appeared in argument 1 of `convert`. "
        "Check that it is validated."
    )


def test_an_argument_of_the_executable() -> None:
    assert detail("command", "name", "(the executable), argument 2", True) == (
        "Request input reached this command unchanged: the value of `name` appeared in argument 2 of the executable. "
        "Check that it is validated."
    )


def test_the_executable_alone() -> None:
    assert detail("command", "name", "(the executable)", True) == (
        "Request input reached this command unchanged: the value of `name` appeared in it. Check that it is validated."
    )


def test_a_file_path() -> None:
    assert detail("file path", "name", "./reports/{id}.csv", True) == (
        "Request input reached this file path unchanged: the value of `name` appeared in it. "
        "Check that it is validated and cannot leave its directory."
    )


def test_a_missing_name_reads_a_parameter() -> None:
    assert detail("command", None, "convert, argument 1", True).startswith(
        "Request input reached this command unchanged: the value of `a parameter`"
    )


def test_an_unconfirmed_row_ends_seen_once() -> None:
    confirmed = detail("command", "name", None, True)
    unconfirmed = detail("command", "name", None, False)
    assert unconfirmed == confirmed + SEEN_ONCE


def test_an_unknown_kind_takes_the_generic_sentence() -> None:
    assert detail("unknown", "name", "target", True) == (
        "Request input reached this sink unchanged: the value of `name` appeared in it. Check that it is validated."
    )


def test_wording_constants_match_bootui() -> None:
    assert SEEN_ONCE == " Seen in one request so far."


# adapted from: SinkWording.java OTHER (first sentence verbatim; sharpit has no recording clear, deviation plan2:O8)
def test_the_other_row_keeps_bootuis_first_sentence() -> None:
    assert OTHER.startswith(
        "Request input reached more sinks than this table keeps apart; their parameters and sinks are counted here. "
    )


def test_the_other_row_tells_the_user_to_restart() -> None:
    assert OTHER == (
        "Request input reached more sinks than this table keeps apart; their parameters and"
        " sinks are counted here. Restart the application to see them again."
    )


def test_sql_text_unknown_position_and_outbound_url_wording() -> None:
    assert detail("SQL text", "name", "SELECT ?", True) == (
        "Request input reached this SQL text unchanged: the value of `name` appeared in it. "
        "Check that it is bound as a parameter, escaped, or chosen from a fixed list."
    )
    assert detail("outbound URL", "q", "https://api.example.com/items?q", True) == (
        "Request input reached this outbound URL unchanged: the value of `q` appeared in it. "
        "Check that it is validated or encoded, and cannot change the host."
    )


def test_sql_text_inside_and_outside_literal_wording() -> None:
    inside = detail("SQL text", "name", "SELECT * FROM users WHERE name = '{name}'", True, location="inside a literal")
    assert inside == (
        "Request input reached this SQL text unchanged: the value of `name` appeared inside a literal. "
        "Check that it is bound as a parameter or escaped."
    )
    outside = detail("SQL text", "sort", "SELECT * FROM users ORDER BY {sort}", True, location="outside a literal")
    assert outside == (
        "Request input reached this SQL text unchanged: the value of `sort` appeared outside a literal, "
        "where a column, a keyword, or an operator stands. Check that it is chosen from a fixed list."
    )
