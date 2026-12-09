# greenfield-shortener (bench problem)

Hidden tests are black-box: they need `requests` and `pytest` available to `python3`
(e.g. `uv run --with requests --with pytest python -m pytest -q hidden_tests/test_blackbox.py`)
and `BASE_URL` pointing at the deployed service, e.g.
`BASE_URL=http://localhost:8080 python3 -m pytest -q hidden_tests/test_blackbox.py`.
