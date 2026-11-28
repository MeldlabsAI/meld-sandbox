#!/usr/bin/env python3
"""Acceptance checks against a DISPOSABLE, already provisioned desktop gateway.

Stops/wakes the VM and moves its mouse. Never point this at an active user's VM.
Start the gateway with --idle-seconds 10 for the optional idle check.
"""
import argparse
import asyncio
import json
from pathlib import Path
import struct
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import httpx
import websockets
from meldsandbox.sdk import Client


async def pointer(url, x, y):
    async with websockets.connect(url.replace('http://', 'ws://').replace('https://', 'wss://'), subprotocols=['binary']) as ws:
        buffer = bytearray()
        async def read(n):
            while len(buffer) < n:
                buffer.extend(await ws.recv())
            value = bytes(buffer[:n]); del buffer[:n]
            return value
        assert await read(12) == b'RFB 003.008\n'
        await ws.send(b'RFB 003.008\n')
        assert 1 in await read((await read(1))[0])
        await ws.send(b'\x01'); assert await read(4) == bytes(4)
        await ws.send(b'\x01')
        init = await read(24); await read(struct.unpack('!I', init[20:24])[0])
        await ws.send(struct.pack('!BBHH', 5, 0, x, y))
        await asyncio.sleep(.3)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--controller-url', required=True)
    p.add_argument('--store', type=Path, required=True)
    p.add_argument('--api-key', default='dev-key')
    p.add_argument('--idle-wait', type=float, default=0, help='Seconds to await automatic idle sleep; 0 skips')
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args()
    private = json.loads(args.store.read_text())
    view = args.controller_url.rstrip('/') + '/w/' + private['view_token'] + '/'
    report = {}
    with httpx.Client(timeout=180) as http, Client(private['api_url'], args.api_key) as client:
        e = client.get(private['environment_id'])
        def control(action):
            r = http.post(view+'action', json={'action': action}); r.raise_for_status(); return r.json()
        def state():
            r = http.get(view+'state'); r.raise_for_status(); return r.json()
        def mouse():
            return e.exec('DISPLAY=:99 xdotool getmouselocation --shell')['stdout'].splitlines()[:2]
        control('wake')
        notes = e.read('/root/personal/notes.json')
        profile = e.exec("cat /root/personal/browser-profile/Default/Preferences")['stdout']
        agent = httpx.Client(base_url=args.controller_url, headers={'Authorization': 'Bearer '+private['agent_token'], 'X-Agent-Worker': 'acceptance'}, timeout=30)
        assert http.get(args.controller_url+'/agent/turn').status_code == 403
        control('agent')
        generation = agent.get('/agent/turn').json()['generation']
        other = http.get(args.controller_url+'/agent/turn', headers={'Authorization': 'Bearer '+private['agent_token'], 'X-Agent-Worker': 'another'})
        assert other.status_code == 409
        before = mouse(); blocked = state()['blocked_inputs']
        asyncio.run(pointer(view+'vnc', 43, 67))
        assert mouse() == before and state()['blocked_inputs'] > blocked
        report['server_blocks_human_input_during_agent_control'] = True
        control('takeover')
        body = {'generation': generation, 'action': {'action': 'key', 'key': 'a'}}
        assert agent.post('/agent/action', json=body).status_code == 409
        summary = state()['summary']
        completion = {'generation': generation, 'summary': 'stale completion'}
        assert agent.post('/agent/finish', json=completion).status_code == 409
        assert state()['control'] == 'human' and state()['summary'] == summary
        asyncio.run(pointer(view+'vnc', 81, 97))
        assert mouse() == ['X=81', 'Y=97']
        report['human_takeover_and_stale_agent_rejection'] = True
        control('agent')
        assert agent.post('/agent/action', json=body).status_code == 409
        fresh = agent.get('/agent/turn').json()['generation']
        r = agent.post('/agent/action', json={'generation': fresh, 'action': {'action': 'screenshot'}})
        assert r.status_code == 200 and len(r.json()['png']) > 1000
        assert agent.post('/agent/finish', json=completion).status_code == 409
        assert state()['control'] == 'agent'
        r = agent.post('/agent/finish', json={'generation': fresh, 'summary': 'acceptance complete'})
        assert r.status_code == 200 and state()['control'] == 'human'
        report['completion_cannot_override_newer_control'] = True
        report['return_requires_fresh_generation'] = True
        control('pause'); control('renew')
        assert http.get(view+'assets/core/rfb.js').status_code == 200
        asyncio.run(pointer(view+'vnc', 200, 200))
        report['stable_gateway_after_preview_renewal'] = True
        if args.idle_wait:
            start = time.monotonic()
            while state()['lifecycle'] != 'stopped' and time.monotonic()-start < args.idle_wait:
                time.sleep(1)
            assert state()['lifecycle'] == 'stopped', 'Observer polling prevented idle sleep'
            report['idle_sleep_seconds'] = round(time.monotonic()-start, 3)
        else:
            control('sleep')
        start = time.monotonic(); status = control('wake')
        report['wake_wall_seconds'] = round(time.monotonic()-start, 3)
        report['wake_service_seconds'] = status['last_wake_seconds']
        assert e.read('/root/personal/notes.json') == notes
        # browser.py independently asserts saved cookie and localStorage on wake.
        assert profile and e.exec('test -s /root/personal/browser-profile/Default/Preferences')['exit_code'] == 0
        report['notes_and_browser_profile_survive_sleep'] = True
        agent.close()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
