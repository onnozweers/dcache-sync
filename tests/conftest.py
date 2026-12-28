import os

# Tests must not show notifications on the desktop of whoever runs them.
os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/nonexistent"
