# Project Task Runner

# List available recipes
default:
    @just --list

# Format code and configuration files
format:
    ruff format .
    ruff check --fix .

# Run code and static type linting checks
lint:
    ruff format --check .
    ruff check .
    mypy custom_components tests

# Run pytest suite with >=90% branch coverage enforcement
test:
    pytest --cov --cov-branch --cov-report=term-missing --cov-fail-under=90

# Run all local checks (tests, format checks, lints)
validate: lint test

# One-time GitHub setup for the issue automation: the repository setting that lets
# workflows open pull requests, and the labels a person applies. Needs gh, logged in as
# an admin of the repository.
setup-github:
    @if [ -x scripts/setup-github.sh ]; then scripts/setup-github.sh; else echo "This project was generated without the issue automation."; fi
