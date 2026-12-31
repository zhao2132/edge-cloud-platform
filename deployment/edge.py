"""Start one simulator with its own persisted identity in the cloud namespace."""

import argparse
import os
import sys

from .common import DeploymentError, ORIGIN, Paths, canonical_node_id, read_json, validate_node


def launch_spec(kind, paths, supplied):
    node = validate_node(read_json(paths.node(kind)))
    env = {key: value for key, value in supplied.items()
           if not key.startswith("CLOUD_")}
    env.update(CLOUD_URL=ORIGIN, CLOUD_NODE_ID=canonical_node_id(node["node_id"]),
               CLOUD_NODE_TOKEN=node["node_token"])
    if kind == "pump":
        args = ["-m", "simulator", "--state", str(paths.pump_state), "--interval", "2"]
    else:
        args = ["-m", "simulator.bike", "--state", str(paths.bike_state), "--interval", "2"]
    return args, env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("pump", "bike"))
    args = parser.parse_args()
    try:
        command, env = launch_spec(args.kind, Paths(), os.environ)
        os.execve(sys.executable, [sys.executable, *command], env)
    except DeploymentError as error:
        raise SystemExit(str(error)) from None
    except OSError:
        raise SystemExit("Unable to read edge credentials or start the simulator.") from None


if __name__ == "__main__":
    main()
