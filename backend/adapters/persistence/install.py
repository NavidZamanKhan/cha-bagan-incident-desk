"""Initialize the owned PostgreSQL audit tables without printing credentials."""

from backend.adapters.persistence._postgres import _install_schema


def main() -> None:
    _install_schema()
    print("Platform PostgreSQL schemas ready")


if __name__ == "__main__":
    main()
