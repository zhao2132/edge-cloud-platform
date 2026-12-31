"""Exercise the ESP32-C3 control loop against a disposable cloud without printing keys."""

from pathlib import Path
import sys
import tempfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk/python/src"))
sys.path.insert(0, str(ROOT))

from demo.run import check_process, request, running_demo
from edge_node_cloud import CloudClient, CloudError


def verify(demo, workers):
    node = demo.esp32_node_id
    viewer = CloudClient(demo.url, demo.viewer_key)
    operator = CloudClient(demo.url, demo.esp32_operator_key)

    def wait_for(probe, description):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            for worker in workers:
                check_process(worker)
            found = probe()
            if found:
                return found
            time.sleep(.1)
        raise RuntimeError("Timed out waiting for " + description)

    def incidents(status):
        return request(demo.port, f"/api/v1/nodes/{node}/alarms?status={status}", demo.viewer_key)

    def latest(point):
        return viewer.query_telemetry(node, device_id="301", point_id=point, limit=1)[0]["value"]

    def switch(value):
        identifier = str(uuid4())
        operator.create_command(node, command_id=identifier, device_id="301", point_id="1002", value=value)

        def receipt():
            command = operator.get_command(node, identifier)
            if command["status"] in ("PENDING", "CLAIMED"):
                return None
            result = command["result"]
            if (command["status"] != "SUCCEEDED" or result["code"] != "READBACK_MATCHED"
                    or result["observed_value"] is not value):
                raise RuntimeError("Fan readback was not confirmed")
            return result

        wait_for(receipt, "fan readback")
        wait_for(lambda: latest("1002") is value, "fan telemetry")

    for client, target, device, point in ((viewer, node, "301", "1002"), (operator, node, "301", "1001"),
                                          (operator, demo.node_id, "101", "1001")):
        try:
            client.create_command(target, command_id=str(uuid4()), device_id=device, point_id=point, value=True)
        except CloudError as error:
            if error.status != 403:
                raise
        else:
            raise RuntimeError("Out-of-scope command was accepted")

    opened = wait_for(lambda: incidents("ACTIVE"), "high temperature")[0]
    if not (opened["opened_value"] > 30 and latest("1002") is False and latest("1003") == 0):
        raise RuntimeError("Unexpected initial station state")
    switch(True)
    wait_for(lambda: latest("1003") == 2400, "fan spin-up")
    closed = wait_for(lambda: next((row for row in incidents("RESOLVED")
                                   if row["incident_id"] == opened["incident_id"]), None), "alarm recovery")
    if closed["resolved_value"] > 28 or incidents("ACTIVE"):
        raise RuntimeError("Alarm did not recover at the configured threshold")
    switch(False)
    wait_for(lambda: latest("1003") == 0, "fan stop")
    return opened["opened_value"], closed["resolved_value"]


def main():
    with tempfile.TemporaryDirectory(prefix="esp32-verification-") as folder:
        with running_demo(Path(folder), interval=.3, management=True, esp32="qemu") as (demo, workers):
            opened, closed = verify(demo, workers)
    print(f"PASS: ESP32-C3 QEMU | alarm {opened} °C | fan ON 2400 rpm | "
          f"recovered {closed} °C | fan OFF 0 rpm | three unauthorized writes denied")


if __name__ == "__main__":
    main()
