.PHONY: check

check:
	uv run --locked --extra dev ty check scripts tests
	uv run --locked --extra dev python -m unittest discover -s tests -b
	uv run --locked --extra dev python scripts/pdf_library.py check
