"""Replaying a dataset should preserve intentional duplicates but tolerate lost acknowledgements."""
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from analytics.dataset import generate
from analytics.replay import replay_dataset
from app.config import Settings
from app.main import create_app
from simulator.node import ProtocolError


def test_checkpoint_survives_ambiguous_replies_and_preserves_duplicate_observations(tmp_path):
    dataset, checkpoint = tmp_path / "data.jsonl", tmp_path / "progress.sqlite3"
    rows = list(generate(60))[:3]
    rows.append(rows[0])
    dataset.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    admin = {"Authorization": "Bearer " + "a" * 40}
    with TestClient(create_app(Settings("a" * 40, tmp_path / "cloud.db"))) as api:
        node = api.post("/api/nodes", headers=admin, json={"name": "history"}).json()
        sent = []

        class Client:
            node_id = node["node_id"]
            origin = "https://test.example"

            def post(self, path, data, expected=200):
                reply = api.post(path, headers={"Authorization": "Bearer " + node["node_token"]}, json=data)
                assert reply.status_code == expected
                if path.endswith("/telemetry"):
                    sent.append(data["sample_id"])
                    if len(sent) == 2:
                        raise ProtocolError("lost response")
                    if len(sent) == 3:
                        return dict(reply.json(), node_id=str(uuid4()))
                return reply.json()

        for reason in ("lost response", "Mismatched"):
            with pytest.raises(RuntimeError, match="after 1 acknowledged rows: " + reason):
                replay_dataset(Client(), dataset, checkpoint=checkpoint)
        assert replay_dataset(Client(), dataset, checkpoint=checkpoint) == 4
        assert replay_dataset(Client(), dataset, checkpoint=checkpoint) == 4
        assert len(sent) == 6 and len(set(sent)) == 4 and sent[1] == sent[2] == sent[3]
        assert sent[0] != sent[-1]
        history = api.get(f"/api/v1/nodes/{node['node_id']}/telemetry/history", headers=admin).json()
        assert len(history["events"]) == 4
        assert all("truth" not in event for event in history["events"])
        for key in ("origin", "node_id"):
            other = Client()
            setattr(other, key, "other")
            with pytest.raises(RuntimeError, match="another dataset"):
                replay_dataset(other, dataset, checkpoint=checkpoint)
        dataset.write_text("{}\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="another dataset"):
            replay_dataset(Client(), dataset, checkpoint=checkpoint)
        assert len(sent) == 6
