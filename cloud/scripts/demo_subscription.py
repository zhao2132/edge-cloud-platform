"""Local subscription demo / 本机临时只读密钥，退出时撤销，不发送写指令。"""
import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import Settings
from app.realtime import StreamTarget
from websockets.asyncio.client import connect


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def admin_request(base_url, path, body):
    request = Request(base_url + path, method='POST',
        headers={'Authorization': 'Bearer ' + Settings.from_env().admin_token, 'Content-Type': 'application/json'},
        data=json.dumps(body).encode())
    with build_opener(NoRedirect()).open(request, timeout=5) as response:
        return json.load(response)


async def subscribe(url, key, target, count):
    async with connect(url, proxy=None, open_timeout=5, close_timeout=2, max_size=65536) as socket:
        await socket.send(json.dumps({'type': 'authenticate', 'api_key': key}))
        await socket.send(json.dumps({'type': 'subscribe', 'targets': [target]}))
        seen = 0
        while seen < count:
            event = json.loads(await asyncio.wait_for(socket.recv(), timeout=60))
            print(json.dumps(event, ensure_ascii=False), flush=True)
            if event.get('type') == 'error':
                raise RuntimeError('Subscription was rejected')
            if event.get('type') == 'telemetry':
                seen += 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cloud-url', default='http://127.0.0.1:18000')
    parser.add_argument('--node-id', type=UUID, required=True)
    parser.add_argument('--device-id', default='101')
    parser.add_argument('--point-id', default='1001')
    parser.add_argument('--count', type=int, default=3)
    args = parser.parse_args()
    created = None
    try:
        url = urlsplit(args.cloud_url)
        # This helper reads this machine's bootstrap token: never send it to arbitrary servers.
        if (url.scheme != 'http' or url.hostname not in {'127.0.0.1', 'localhost'}
                or url.username or url.password or url.query or url.fragment or url.path not in {'', '/'}):
            raise ValueError('This local demo requires a loopback HTTP URL')
        _ = url.port
        if not 1 <= args.count <= 100:
            raise ValueError('count must be between 1 and 100')
        base = args.cloud_url.rstrip('/')
        target = StreamTarget(node_id=args.node_id, device_id=args.device_id, point_id=args.point_id)
        created = admin_request(base, '/api/api-keys', {
            'name': 'local-subscription-demo', 'role': 'viewer',
            'expires_at': (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
            'grants': [{'node_id': str(target.node_id), 'collector_id': target.device_id,
                        'tag_id': target.point_id, 'can_write': False}],
        })
        print('Temporary viewer key created / 已创建临时只读密钥（不显示密钥内容）。', flush=True)
        ws_url = urlunsplit(('ws', url.netloc, '/api/v1/stream', '', ''))
        asyncio.run(subscribe(ws_url, created['api_key'], target.model_dump(mode='json'), args.count))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        # No raw server bodies or credential-bearing exceptions in the console.
        print('Subscription failed / 请检查服务、权限与边缘上报。Error type:', type(error).__name__)
        return 1
    finally:
        if created is not None:
            try:
                admin_request(base, f"/api/api-keys/{created['key_id']}/revoke", {})
                print('Temporary key revoked / 临时密钥已撤销。')
            except Exception:
                print('Could not revoke the temporary key / 临时密钥撤销失败；它会在创建10分钟后过期。')


if __name__ == '__main__':
    raise SystemExit(main())
