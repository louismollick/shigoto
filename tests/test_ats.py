from collections.abc import Callable
from pathlib import Path

import pytest
from pytest import LogCaptureFixture, MonkeyPatch

from shigoto.config import SlugBoard, load_config
from shigoto.db import Store
from shigoto.models import Job, job_json
from shigoto.normalize import CityMatcher
from shigoto.sources import ats

BOARD = SlugBoard(name='Acme', slug='acme')


def test_riverside_street_only_location_is_scoped_to_its_board(monkeypatch: MonkeyPatch) -> None:
    config = load_config(Path("config.yaml"))
    matcher = CityMatcher(config.cities)
    board = next(b for b in config.boards.greenhouse if b.slug == "riversidenaturalfoodsltd")
    locations = ["2233 Sheppard Ave W", "2233 Sheppard Avenue West", "2239 Sheppard Ave W", "2233 Sheppard Ave W, UK"]
    rows = [{"id": i, "title": "Food Safety & Quality Assurance Technician", "location": {"name": location}}
            for i, location in enumerate(locations, 1)]
    monkeypatch.setattr(ats._session, "get_json", lambda url: {"jobs": rows})
    jobs = ats.greenhouse_board(board)
    assert jobs[0].location == "2233 Sheppard Ave W, Toronto, ON"
    assert [matcher.match(j.location) for j in jobs] == ["Toronto", "Toronto", None, None]
    assert all(matcher.match(j.location) is None for j in ats.greenhouse_board(BOARD))


@pytest.mark.parametrize("page_size", [100, 25])
def test_maple_leaf_search_pages_through_canadian_results(tmp_path: Path, monkeypatch: MonkeyPatch,
                                                         page_size: int) -> None:
    config = load_config(Path("config.yaml"))
    board = next(b for b in config.boards.smartrecruiters if b.slug == "MapleLeafFoodsInc")
    source = ats.SmartRecruitersSource([board], ["FSQA"], config.title_keywords, bool, Store(tmp_path / "jobs.db"))
    rows = [{"id": str(i)} for i in range(page_size + 1)]
    offsets: list[int] = []

    def page(url: str, *, params: dict[str, int | str]) -> dict[str, object]:
        assert url.endswith("/MapleLeafFoodsInc/postings")
        offset = int(params["offset"])
        assert params == {"q": "FSQA", "country": "ca", "limit": 100, "offset": offset}
        offsets.append(offset)
        return {"content": rows[offset:offset + page_size], "totalFound": len(rows)}

    monkeypatch.setattr(ats._session, "get_json", page)
    assert source._search(board.slug, "FSQA") == rows
    assert offsets == [0, page_size]


@pytest.mark.parametrize('fetch,rows', [
    (ats.greenhouse_board, [None, {}, {'id': 'bad', 'location': 'malformed'},
                           {'id': '1', 'title': 'Quality technician', 'location': {'name': 'Toronto'}}]),
    (ats.lever_board, [None, {}, {'id': 'bad', 'categories': 'malformed'},
                      {'id': '1', 'text': 'Quality technician', 'categories': {'allLocations': ['Toronto']}}]),
    (ats.ashby_board, [None, {}, {'id': 'bad', 'secondaryLocations': ['malformed']},
                      {'id': 'hidden', 'isListed': False}, {'id': '1', 'title': 'Quality technician', 'location': 'Toronto'}]),
])
def test_malformed_rows_keep_whole_board_survivors(monkeypatch: MonkeyPatch, caplog: LogCaptureFixture,
                                                  fetch: Callable[[SlugBoard], list[Job]], rows: list[object]) -> None:
    monkeypatch.setattr(ats._session, 'get_json', lambda url: rows if fetch == ats.lever_board else {'jobs': rows})
    [job] = fetch(BOARD)
    assert job.source_id == 'acme:1' and job.location == 'Toronto'
    assert 'malformed posting, skipping' in caplog.text


def test_malformed_smartrecruiters_row_keeps_later_jobs(tmp_path: Path, monkeypatch: MonkeyPatch,
                                                      caplog: LogCaptureFixture) -> None:
    monkeypatch.setattr(ats.SmartRecruitersSource, '_search', lambda *args: [
        None, {}, {'id': 'bad', 'location': 'malformed'},
        {'id': '1', 'name': 'Quality technician', 'location': {'fullLocation': 'Toronto'}},
    ])
    monkeypatch.setattr(ats._session, 'get_json', lambda url: {'jobAd': {'sections': {'description': {'text': 'Test samples.'}}}})
    source = ats.SmartRecruitersSource([BOARD], ['quality'], ['quality'], lambda s: True, Store(tmp_path / "jobs.db"))
    [job] = list(source.fetch())
    assert job.source_id == 'acme:1' and 'Test samples.' in job.description
    assert 'malformed posting, skipping' in caplog.text


def test_smartrecruiters_partial_sighting_keeps_rejected_details(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    store = Store(tmp_path / "jobs.db")
    source = ats.SmartRecruitersSource([BOARD], ["QA"], ["QA"], lambda s: True, store)
    monkeypatch.setattr(ats._session, "get_json", lambda url: {
        "compensation": {"min": 60000, "period": "YEARLY", "currency": "CAD"},
    })
    old = source._detail(BOARD, {"id": "1", "name": "Technician", "typeOfEmployment": {"label": "Full-time"}}, "Toronto")
    store.reject(old, job_json(old), "title", "t1")
    monkeypatch.setattr(ats._session, "get_json", lambda url: {})
    posting = {"id": "1", "name": "QA Technician", "typeOfEmployment": {"label": "Part-time"},
               "releasedDate": "2026-12-01"}
    new = source._detail(BOARD, posting, "Calgary")
    assert new.job_type == "Part-time" and str(new.posted_date) == "2026-12-01"
    assert (new.title, new.location, new.salary) == ("QA Technician", "Calgary", "Employer: from 60,000 CAD yearly")
