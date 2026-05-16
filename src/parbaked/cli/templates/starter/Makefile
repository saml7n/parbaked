.PHONY: dev install clean

install:
	uv sync

dev: install
	uv run uvicorn main:app --reload --port 8000

clean:
	rm -f *.db .parbaked.json
