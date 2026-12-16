"""Command-line entry point for a local Repo2skills checkout."""

from pathlib import Path

from src.cli import main

if __name__ == "__main__":
    main(Path(__file__).resolve().parent)
