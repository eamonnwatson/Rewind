import getpass
import logging
import sys

from rewind.auth import hash_password
from rewind.config import Settings

MINIMUM = 12


def main() -> None:
    command = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if command == "set-password":
        password = getpass.getpass("New admin password: ", stream=sys.stderr)
        if len(password) < MINIMUM:
            raise SystemExit(f"Use at least {MINIMUM} characters.")
        if password != getpass.getpass("Again: ", stream=sys.stderr):
            raise SystemExit("The passwords do not match.")
        target = Settings.from_env().password_hash_file
        target.touch(mode=0o600)
        target.chmod(0o600)
        target.write_text(hash_password(password))
        print(f"Password saved to {target}", file=sys.stderr)
    elif command == "serve":
        import uvicorn

        from rewind.app import create_app

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        uvicorn.run(create_app(Settings.from_env()), host="0.0.0.0", port=8020, proxy_headers=False)
    else:
        raise SystemExit("usage: python -m rewind [serve | set-password]")


if __name__ == "__main__":
    main()
