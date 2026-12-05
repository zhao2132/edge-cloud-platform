"""Run with python -m bridge --config .bridge.json [--once]."""

import argparse
import time
from pathlib import Path

from bridge.config import ROOT, BridgeConfig, BridgeError
from bridge.commands import command_cycle
from bridge.runner import poll_once
from bridge.transport import command_client, edge_client


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / ".bridge.json")
    parser.add_argument("--once", action="store_true", help="Run one polling cycle / 只读取并上传一轮")
    args = parser.parse_args()
    try:
        config = BridgeConfig.load(args.config.resolve())
        client = edge_client(config)
        writer = command_client(config) if config.enable_commands else None
        failures = 0
        while True:
            commands = command_cycle(config, writer)
            if config.enable_commands:
                print(f"Commands / 指令处理: {commands.executed}; reported / 结果回报: {commands.reported}", flush=True)
            result = poll_once(config, client)
            print(f"Uploaded / 已上传: {result.uploaded}; failed / 失败: {len(result.errors)}", flush=True)
            errors = commands.errors + result.errors
            for error in errors:
                print(error, flush=True)
            if args.once:
                return 1 if errors else 0
            # Re-read current values next cycle. Never silently retry an ambiguous POST.
            failures = min(failures + 1, 6) if result.errors and not result.uploaded else 0
            time.sleep(min(config.poll_seconds * 2**failures, 60))
    except BridgeError as error:
        print(str(error))
        return 1
    except KeyboardInterrupt:
        print("Bridge stopped / 适配器已停止。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
