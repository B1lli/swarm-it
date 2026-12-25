"""Tiny CSV helpers with two independent edge-case bugs."""


def normalize_header(raw: str) -> str:
    return raw.strip().lower()


def parse_csv_row(line: str) -> list:
    return line.split(",")
