"""One company moving its job board must not stop the daily run for the other 70+ boards."""

from types import SimpleNamespace

from jobradar.cli import ingest_exit_code


def rows(failed: int, total: int = 73):
    return [SimpleNamespace(status="failed" if i < failed else "landed", source="ashby",
                            company=f"c{i}", error_type="board_not_found")
            for i in range(total)]  # fmt: skip


def test_all_boards_landed_passes():
    assert ingest_exit_code(rows(0)) == 0


def test_one_dead_board_warns_but_the_run_continues(capsys):
    assert ingest_exit_code(rows(1)) == 0
    assert "::warning title=Board failed::ashby/c0: board_not_found" in capsys.readouterr().out


def test_many_failed_boards_is_an_outage_and_stops_the_run():
    assert ingest_exit_code(rows(8)) == 1  # more than 10% of 73
    assert ingest_exit_code(rows(73)) == 1
