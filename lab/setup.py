"""Initialize credentials and authorize additional workers."""

import argparse
import json
import os
from pathlib import Path
import secrets
import tempfile

from .controller import NODE_ID
from .queue import ROLES


def write_new(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as file:
        file.write(text)


def write_inventory(path, inventory):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".workers-",
        delete=False,
    ) as file:
        temporary_path = Path(file.name)
        json.dump(inventory, file, indent=2)
        file.write("\n")
    try:
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)


def add_worker(root, node, roles):
    if not NODE_ID.fullmatch(node):
        raise ValueError("Worker IDs must be 1 to 48 lowercase letters, digits or hyphens.")
    if "diagnostic" in roles and len(roles) != 1:
        raise ValueError("Use a dedicated diagnostic worker.")
    inventory_path = root / "controller" / "workers.json"
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    if node in inventory:
        if inventory[node]["roles"] != roles:
            raise ValueError("Worker already exists with different profiles. Edit the private inventory.")
        secret = inventory[node]["token"]
    else:
        secret = secrets.token_urlsafe(32)
        inventory[node] = {"token": secret, "roles": roles}
        write_inventory(inventory_path, inventory)
    path = root / "workers" / (node + ".token")
    if not path.exists():
        write_new(path, secret + "\n")
    elif path.read_text(encoding="utf-8").strip() != secret:
        raise ValueError("Worker token file differs from inventory. Resolve before using this worker.")
    print(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--secrets", default="secrets")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("init")
    add = commands.add_parser("add-worker")
    add.add_argument("node")
    add.add_argument("roles", nargs="+", choices=ROLES)
    args = parser.parse_args()
    if os.name == "posix":
        os.umask(0o077)
    root = Path(args.secrets)
    try:
        if args.action == "init":
            operator = root / "controller" / "operator.token"
            inventory = root / "controller" / "workers.json"
            if not operator.exists():
                write_new(operator, secrets.token_urlsafe(32) + "\n")
            if not inventory.exists():
                write_new(inventory, "{}\n")
            print(operator)
            add_worker(root, "desktop", ["fast"])
            add_worker(root, "smoke", ["diagnostic"])
        else:
            add_worker(root, args.node, list(dict.fromkeys(args.roles)))
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
