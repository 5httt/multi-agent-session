"""Start the local workbench from the repository root."""

from backend.room_app import (
    BASE, CONTROLS, SCHEMA, ApiError, RoomService, drivers, framework, main, make_server,
)


if __name__ == "__main__":
    main()
